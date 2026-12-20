"""HTTP black-box conformance tests for Disputes, Rollback, Expiry, and Taint.

Covers Stage 2 (append-only `TX_VOIDED`, causal prefix pop, `appeal_cooldown_sec`
and `APPEAL_COOLDOWN_ACTIVE`, fresh TTL reset after cooldown, Truncate-on-Forward-
Progress seal, non-rejecting `MAX_VOID_DEPTH` and `max_voids_per_node` limits,
atomic Fraud Kill-Switch bypassing cooldown, pure derived `EXPIRED`, derived
transitive `TAINTED` quarantine / self-heal / permanent taint after seal, and
the decoupled Dispute Pool with optimistic forward progress + `exclude_disputed`)
and Stage 4.3 (`409 STAGE_INVALIDATED` early abort on `RENEW` / `SUBMIT`).

Zero imports from `src/avgrs` are permitted.
"""

from __future__ import annotations

import json
import uuid

import pytest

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
    create_accepted_node,
    idempotency_key,
    make_artifact_ref,
    register_active_direction,
    submit_proposal,
    upload_blob,
)


def _get_node(client: ApiClient, node_id: str) -> dict[str, object]:
    resp = client.get(f"{API_PREFIX}/nodes/{node_id}", auth=False)
    assert resp.status == 200, f"GET /nodes/{node_id} failed: {resp.text()}"
    return resp.json_dict()


def _get_events(client: ApiClient, node_id: str) -> list[dict[str, object]]:
    resp = client.get(f"{API_PREFIX}/nodes/{node_id}/events", auth=False)
    assert resp.status == 200, f"GET /nodes/{node_id}/events failed: {resp.text()}"
    body = resp.json_dict()
    events = body["events"]
    assert isinstance(events, list)
    return events


def _open_dispute(
    disputer_client: ApiClient,
    node_id: str,
    target_tx_id: str,
    *,
    reason_code: str = "AUDIT_ERROR",
    rationale: str = "Challenging transition fidelity.",
    evidence_artifacts: list[dict[str, object]] | None = None,
    idem_key: str | None = None,
) -> dict[str, object]:
    resp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": target_tx_id,
            "reason_code": reason_code,
            "rationale": rationale,
            "evidence_artifacts": evidence_artifacts or [],
        },
        idem_key=idem_key,
    )
    assert resp.status == 201, (
        f"POST /nodes/{node_id}/disputes failed ({resp.status}): {resp.text()}"
    )
    return resp.json_dict()


def _adjudicate_dispute(
    arbiter_client: ApiClient,
    direction_id: str,
    *,
    verdict: str,
    reason_code: str = "ARBITER_DECISION",
    adjudication_receipt: dict[str, object] | None = None,
    worker_id: str = "arbiter-worker",
) -> tuple[dict[str, object], dict[str, object]]:
    lease = claim_lease_ok(
        arbiter_client,
        "DISPUTE_REVIEW",
        direction_ids=[direction_id],
        worker_id=worker_id,
    )
    resp = arbiter_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "verdict": verdict,
            "reason_code": reason_code,
            "adjudication_receipt": adjudication_receipt
            if adjudication_receipt is not None
            else {"verdict": verdict},
        },
        idem_key=idempotency_key("disp"),
    )
    assert resp.status == 200, (
        f"Dispute review submit failed ({resp.status}): {resp.text()}"
    )
    return lease, resp.json_dict()


# ---------------------------------------------------------------------------
# 1. Dispute Pool lifecycle, filtering, dismissal, expiry & idempotency
# ---------------------------------------------------------------------------


def test_dispute_pool_open_list_get_dismiss_and_reject_node_created(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Open, filter, inspect, and DISMISS a dispute; NODE_CREATED is non-voidable."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        dispute_ttl=1800.0,
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    create_tx_id = str(created["head_tx_id"])

    # NODE_CREATED (seq=1) is permanent and cannot be disputed.
    bad_disp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": create_tx_id,
            "reason_code": "INVALID_ROOT",
            "rationale": "Attempt to void creation event",
        },
    )
    assert_error(bad_disp, 409, "INVALID_TRANSITION")

    # Advance to VERIFIED so there is a voidable STAGE_ADVANCED transaction.
    _, ver_submit = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver_submit["tx_ids"][0])

    # Attach optional counter-evidence artifact and use Idempotency-Key.
    counter_meta = upload_blob(
        disputer_client,
        b"counter-evidence-report",
        media_type="text/plain",
    )
    idem = idempotency_key("open-disp")
    dispute = _open_dispute(
        disputer_client,
        node_id,
        ver_tx_id,
        reason_code="RUBRIC_MISMATCH",
        rationale="Auditor missed hypothesis constraint.",
        evidence_artifacts=[make_artifact_ref("counter_evidence", counter_meta)],
        idem_key=idem,
    )
    dispute_id = str(dispute["dispute_id"])
    assert dispute["direction_id"] == dir_id
    assert dispute["node_id"] == node_id
    assert dispute["target_tx_id"] == ver_tx_id
    assert dispute["status"] == "OPEN"
    assert dispute["opened_by"]
    assert dispute["expires_at"] == pytest.approx(
        float(dispute["opened_at"]) + 1800.0, abs=1e-3
    )
    assert dispute["resolved_by"] is None
    assert dispute["resolved_at"] is None
    assert dispute["resolution_tx_ids"] == []
    assert dispute["resolution_reason_code"] is None

    # Idempotency replay with identical body returns same dispute; conflict -> 409.
    replay = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": ver_tx_id,
            "reason_code": "RUBRIC_MISMATCH",
            "rationale": "Auditor missed hypothesis constraint.",
            "evidence_artifacts": [make_artifact_ref("counter_evidence", counter_meta)],
        },
        idem_key=idem,
    )
    assert replay.status in (200, 201), replay.text()
    assert replay.json_dict()["dispute_id"] == dispute_id

    conflict = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": ver_tx_id,
            "reason_code": "DIFFERENT_REASON",
            "rationale": "Different body with same idempotency key.",
            "evidence_artifacts": [],
        },
        idem_key=idem,
    )
    assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")

    # GET /disputes filtering by direction_id, status=OPEN, and node_id.
    list_resp = disputer_client.get(
        f"{API_PREFIX}/disputes",
        params={"direction_id": dir_id, "status": "OPEN", "node_id": node_id},
        auth=False,
    )
    assert list_resp.status == 200, list_resp.text()
    listed = list_resp.json_dict()["items"]
    assert isinstance(listed, list)
    assert [d["dispute_id"] for d in listed] == [dispute_id]

    # GET /disputes/{dispute_id} matches.
    get_resp = disputer_client.get(f"{API_PREFIX}/disputes/{dispute_id}", auth=False)
    assert get_resp.status == 200, get_resp.text()
    assert get_resp.json_dict()["dispute_id"] == dispute_id

    # Claim DISPUTE_REVIEW lease and DISMISS.
    lease, submit_res = _adjudicate_dispute(
        arbiter_client,
        dir_id,
        verdict="DISMISS",
        reason_code="NO_DEFECT_FOUND",
    )
    assert lease["work_kind"] == "DISPUTE_REVIEW"
    assert lease["dispute_id"] == dispute_id
    assert lease["dispute"]["dispute_id"] == dispute_id
    assert submit_res["gate_outcome"] == "COMMIT"
    assert submit_res["dispute_status"] == "DISMISSED"
    assert submit_res["tx_ids"] == []
    assert submit_res["effective_stage"] == "VERIFIED"

    # Resolved dispute detail reflects DISMISSED; node has zero open disputes.
    after_disp = disputer_client.get(
        f"{API_PREFIX}/disputes/{dispute_id}", auth=False
    ).json_dict()
    assert after_disp["status"] == "DISMISSED"
    assert after_disp["resolved_by"] is not None
    assert after_disp["resolved_at"] is not None
    assert after_disp["resolution_tx_ids"] == []

    node_after = _get_node(proposer_client, node_id)
    assert node_after["effective_stage"] == "VERIFIED"
    assert node_after["disputes"] == {"open_count": 0, "contested_tx_ids": []}


def test_dispute_ttl_expiry_via_test_clock(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Unresolved disputes expire after `dispute_ttl` and clear node open_count."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        dispute_ttl=120.0,
        stage_ttls={
            "proposal_sec": 3600.0,
            "verified_sec": 3600.0,
            "evidenced_sec": 3600.0,
        },
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    _, ver_submit = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver_submit["tx_ids"][0])

    dispute = _open_dispute(disputer_client, node_id, ver_tx_id)
    dispute_id = str(dispute["dispute_id"])
    assert _get_node(proposer_client, node_id)["disputes"]["open_count"] == 1

    # Advance past dispute_ttl (120s) without resolving.
    advance_clock(anon_client, 125.0)

    detail = disputer_client.get(
        f"{API_PREFIX}/disputes/{dispute_id}", auth=False
    ).json_dict()
    assert detail["status"] == "EXPIRED"

    # Node disclaimer is cleared and DISPUTE_REVIEW queue has no eligible work.
    assert _get_node(proposer_client, node_id)["disputes"] == {
        "open_count": 0,
        "contested_tx_ids": [],
    }
    claim_resp = claim_lease(arbiter_client, "DISPUTE_REVIEW", direction_ids=[dir_id])
    assert claim_resp.status == 204, claim_resp.text()


# ---------------------------------------------------------------------------
# 2. Optimistic forward progress, disputes disclaimer & exclude_disputed=true
# ---------------------------------------------------------------------------


def test_optimistic_forward_progress_and_exclude_disputed_filter(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
) -> None:
    """Open dispute exposes disclaimer & exclude_disputed filter without blocking."""
    direction = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    _, ver_submit = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver_submit["tx_ids"][0])

    # Open a dispute on the VERIFIED transition.
    _open_dispute(disputer_client, node_id, ver_tx_id)

    # Node detail & list expose disputes: {open_count, contested_tx_ids}.
    node_detail = _get_node(proposer_client, node_id)
    assert node_detail["disputes"]["open_count"] == 1
    assert ver_tx_id in node_detail["disputes"]["contested_tx_ids"]

    list_all = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes", auth=False
    ).json_dict()["items"]
    assert any(n["node_id"] == node_id for n in list_all)

    list_uncontested = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        params={"exclude_disputed": True},
        auth=False,
    ).json_dict()["items"]
    assert all(n["node_id"] != node_id for n in list_uncontested)

    # Risk-averse runner with exclude_disputed=True skips contested node (204).
    skipped = claim_lease(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        exclude_disputed=True,
    )
    assert skipped.status == 204, skipped.text()

    # Optimistic runner with exclude_disputed=False claims it and sees disclaimer.
    evid_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        exclude_disputed=False,
    )
    assert evid_lease["node_id"] == node_id
    assert evid_lease["disputes"]["open_count"] == 1
    assert ver_tx_id in evid_lease["disputes"]["contested_tx_ids"]

    # Submit evidence & acceptance optimistically while dispute remains OPEN!
    log_meta = upload_blob(
        evidencer_client,
        json.dumps({"score": 0.91}).encode("utf-8"),
        media_type="application/json",
    )
    evid_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{evid_lease['lease_id']}/submit",
        json_body={
            "claim_token": evid_lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.91},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        },
        idem_key=idempotency_key("opt-evid"),
    )
    assert evid_resp.status == 200, evid_resp.text()
    assert evid_resp.json_dict()["effective_stage"] == "EVIDENCED"

    advance_node_to_accepted(dir_id, reviewer_client=reviewer_client)
    accepted = _get_node(proposer_client, node_id)
    assert accepted["effective_stage"] == "ACCEPTED"
    assert accepted["disputes"]["open_count"] == 1

    # Frontier also honors exclude_disputed=true vs default.
    frontier_default = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier", auth=False
    ).json_dict()["items"]
    assert [n["node_id"] for n in frontier_default] == [node_id]

    frontier_clean = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        params={"exclude_disputed": True},
        auth=False,
    ).json_dict()["items"]
    assert frontier_clean == []


# ---------------------------------------------------------------------------
# 3. Surgical undo, causal prefix pop & SUPERSEDED disputes
# ---------------------------------------------------------------------------


def test_surgical_undo_and_causal_prefix_pop(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Voiding an earlier stage pops its entire causal suffix; late undo is surgical."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
    )
    dir_id = str(direction["direction_id"])

    # Node 1: undo tx_ver (PROPOSAL -> VERIFIED) pops tx_ver, tx_evid, tx_acc.
    node1 = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    node1_id = str(node1["node_id"])
    chain1 = node1["active_chain"]
    assert isinstance(chain1, list) and len(chain1) == 4
    tx_ver_1 = str(chain1[1]["tx_id"])
    tx_evid_1 = str(chain1[2]["tx_id"])
    tx_acc_1 = str(chain1[3]["tx_id"])

    # Open an extra dispute on tx_acc_1 to verify SUPERSEDED when tx_ver_1 is voided.
    disp_ver = _open_dispute(disputer_client, node1_id, tx_ver_1, reason_code="EARLY")
    disp_acc = _open_dispute(disputer_client, node1_id, tx_acc_1, reason_code="LATE")

    # Claim DISPUTE_REVIEW leases until we adjudicate disp_ver (handle FIFO/EDF order).
    claimed_leases: list[dict[str, object]] = []
    target_lease: dict[str, object] | None = None
    for _ in range(2):
        lease = claim_lease_ok(
            arbiter_client,
            "DISPUTE_REVIEW",
            direction_ids=[dir_id],
            worker_id=f"arbiter-{uuid.uuid4().hex[:6]}",
        )
        if lease["dispute_id"] == disp_ver["dispute_id"]:
            target_lease = lease
            break
        claimed_leases.append(lease)

    # Release any other claimed lease so state is clean.
    for other in claimed_leases:
        arbiter_client.post(
            f"{API_PREFIX}/leases/{other['lease_id']}/release",
            json_body={"claim_token": other["claim_token"], "reason": "requeue"},
        )
    assert target_lease is not None

    submit_resp = arbiter_client.post(
        f"{API_PREFIX}/leases/{target_lease['lease_id']}/submit",
        json_body={
            "claim_token": target_lease["claim_token"],
            "verdict": "UPHOLD_ROLLBACK",
            "reason_code": "BAD_SEMANTIC_AUDIT",
            "adjudication_receipt": {"verified_defect": True},
        },
        idem_key=idempotency_key("undo-prefix"),
    )
    assert submit_resp.status == 200, submit_resp.text()
    submit_data = submit_resp.json_dict()
    assert submit_data["gate_outcome"] == "COMMIT"
    assert submit_data["dispute_status"] == "UPHELD_ROLLBACK"
    assert submit_data["effective_stage"] == "PROPOSAL"
    assert len(submit_data["tx_ids"]) == 1
    void_tx_id = str(submit_data["tx_ids"][0])

    # Causal prefix pop: active_chain shrinks to [NODE_CREATED], redo_stack holds 3.
    after1 = _get_node(proposer_client, node1_id)
    assert after1["effective_stage"] == "PROPOSAL"
    assert len(after1["active_chain"]) == 1
    redo = after1["redo_stack"]
    assert redo["depth"] == 3
    assert redo["void_depth"] == 1
    assert redo["total_voids"] == 1
    assert redo["last_void_tx_id"] == void_tx_id
    assert set(redo["voided_tx_ids"]) == {tx_ver_1, tx_evid_1, tx_acc_1}

    # Append-only log preserves all 5 events (NODE_CREATED + 3 advances + TX_VOIDED).
    events1 = _get_events(proposer_client, node1_id)
    assert len(events1) == 5
    assert events1[-1]["kind"] == "TX_VOIDED"
    assert events1[-1]["target_tx_id"] == tx_ver_1

    # Downstream dispute targeting the now-popped tx_acc_1 becomes SUPERSEDED.
    late_disp_after = disputer_client.get(
        f"{API_PREFIX}/disputes/{disp_acc['dispute_id']}", auth=False
    ).json_dict()
    assert late_disp_after["status"] == "SUPERSEDED"

    # Node 2: surgical undo of ONLY tx_acc reverts strictly to EVIDENCED.
    node2 = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    node2_id = str(node2["node_id"])
    tx_acc_2 = str(node2["head_tx_id"])
    _open_dispute(disputer_client, node2_id, tx_acc_2, reason_code="ACC_ONLY")
    _, res2 = _adjudicate_dispute(
        arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK", reason_code="SURGICAL"
    )
    assert res2["effective_stage"] == "EVIDENCED"
    after2 = _get_node(proposer_client, node2_id)
    assert len(after2["active_chain"]) == 3
    assert after2["redo_stack"]["depth"] == 1
    assert after2["redo_stack"]["voided_tx_ids"] == [tx_acc_2]


# ---------------------------------------------------------------------------
# 4. appeal_cooldown_sec, APPEAL_COOLDOWN_ACTIVE, redo during cooldown & fresh TTL
# ---------------------------------------------------------------------------


def test_appeal_cooldown_blocks_forward_and_resets_fresh_ttl_after_cooldown(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Undo enters cooldown: forward blocked (APPEAL_COOLDOWN_ACTIVE), TTL resets."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=300.0,
        max_concurrent_leases=2,
        required_evidence_count=1,
        max_lease_ttl=900.0,
        stage_ttls={
            "proposal_sec": 600.0,
            "verified_sec": 600.0,
            "evidenced_sec": 600.0,
        },
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # Advance 400s into VERIFIED so remaining original TTL is only 200s.
    advance_clock(anon_client, 400.0)

    # Two distinct evidencers claim concurrent EVIDENCE_RUN leases pinned to tx_ver.
    lease1 = claim_lease_ok(
        evidencer_client, "EVIDENCE_RUN", direction_ids=[dir_id], worker_id="ev1"
    )
    lease2 = claim_lease_ok(
        evidencer2_client, "EVIDENCE_RUN", direction_ids=[dir_id], worker_id="ev2"
    )

    # Evidencer 1 submits and advances node to EVIDENCED.
    meta1 = upload_blob(
        evidencer_client,
        json.dumps({"score": 0.77}).encode("utf-8"),
        media_type="application/json",
    )
    ev1_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{lease1['lease_id']}/submit",
        json_body={
            "claim_token": lease1["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.77},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", meta1)],
        },
        idem_key=idempotency_key("ev1"),
    )
    assert ev1_resp.status == 200, ev1_resp.text()
    tx_evid = str(ev1_resp.json_dict()["tx_ids"][0])

    # Undo tx_evid -> node reverts to VERIFIED with appeal_cooldown_sec=300s.
    _open_dispute(disputer_client, node_id, tx_evid)
    _, undo_res = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert undo_res["effective_stage"] == "VERIFIED"

    reverted = _get_node(proposer_client, node_id)
    cooldown_until = float(reverted["cooldown_until"])
    stage_deadline = float(reverted["stage_deadline"])
    assert cooldown_until > 0.0
    # Fresh verified_sec (600s) starts AFTER cooldown_until!
    assert stage_deadline == pytest.approx(cooldown_until + 600.0, abs=1e-2)

    # During cooldown: fresh claim returns 204 (not eligible while in cooldown).
    during_claim = claim_lease(
        evidencer3_client, "EVIDENCE_RUN", direction_ids=[dir_id], worker_id="ev3"
    )
    assert during_claim.status == 204, during_claim.text()

    # Existing lease2 (pinned to restored head tx_ver) attempting forward submit
    # during cooldown MUST be blocked with 409 APPEAL_COOLDOWN_ACTIVE.
    meta2 = upload_blob(
        evidencer2_client,
        json.dumps({"score": 0.80}).encode("utf-8"),
        media_type="application/json",
    )
    blocked_submit = evidencer2_client.post(
        f"{API_PREFIX}/leases/{lease2['lease_id']}/submit",
        json_body={
            "claim_token": lease2["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.80},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", meta2)],
        },
        idem_key=idempotency_key("ev2-cooldown"),
    )
    assert_error(blocked_submit, 409, "APPEAL_COOLDOWN_ACTIVE")

    # Advance past cooldown_until (+305s) + 500s into the fresh TTL (total 805s > 600s).
    # Node MUST STILL be VERIFIED (never insta-expired!) and now claimable.
    advance_clock(anon_client, 305.0)
    advance_clock(anon_client, 500.0)
    still_alive = _get_node(proposer_client, node_id)
    assert still_alive["effective_stage"] == "VERIFIED"

    # Advance remaining 105s past cooldown_until + 600s -> now derives EXPIRED.
    advance_clock(anon_client, 105.0)
    expired = _get_node(proposer_client, node_id)
    assert expired["effective_stage"] == "EXPIRED"
    assert expired["base_stage"] == "VERIFIED"


def test_redo_allowed_during_appeal_cooldown(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Appealing (redoing) a TX_VOIDED event succeeds during appeal_cooldown_sec."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=600.0,
        stage_ttls={
            "proposal_sec": 300.0,
            "verified_sec": 300.0,
            "evidenced_sec": 300.0,
        },
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    _, ver_submit = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver_submit["tx_ids"][0])

    # Undo VERIFIED -> PROPOSAL; enters 600s cooldown.
    _open_dispute(disputer_client, node_id, ver_tx_id)
    _, undo_res = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    void_tx_id = str(undo_res["tx_ids"][0])
    assert _get_node(proposer_client, node_id)["cooldown_until"] is not None

    # Advance only 60s (still deep inside 600s cooldown).
    advance_clock(anon_client, 60.0)

    # Open appeal targeting void_tx_id and UPHOLD_ROLLBACK (Redo) during cooldown!
    _open_dispute(
        disputer_client, node_id, void_tx_id, reason_code="APPEAL_WRONGFUL_UNDO"
    )
    _, redo_res = _adjudicate_dispute(
        arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK", reason_code="REDO_UPHELD"
    )
    assert redo_res["gate_outcome"] == "COMMIT"
    assert redo_res["effective_stage"] == "VERIFIED"

    restored = _get_node(proposer_client, node_id)
    assert restored["effective_stage"] == "VERIFIED"
    assert restored["cooldown_until"] is None
    assert restored["redo_stack"]["depth"] == 0
    assert restored["redo_stack"]["void_depth"] == 2
    assert restored["redo_stack"]["total_voids"] == 2
    assert restored["stage_deadline"] is not None


# ---------------------------------------------------------------------------
# 5. Truncate-on-Forward-Progress seal
# ---------------------------------------------------------------------------


def test_truncate_on_forward_progress_seals_redo_stack(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Committing a new forward transition clears redo_stack and seals prior undo."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    _, ver1 = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver1_tx_id = str(ver1["tx_ids"][0])

    # Undo ver1 -> PROPOSAL.
    _open_dispute(disputer_client, node_id, ver1_tx_id)
    _, undo_res = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    void_tx_id = str(undo_res["tx_ids"][0])
    assert _get_node(proposer_client, node_id)["redo_stack"]["depth"] == 1

    # Commit a NEW forward SEMANTIC_AUDIT PASS (seals redo_stack).
    _, ver2 = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    assert ver2["tx_ids"][0] != ver1_tx_id

    sealed = _get_node(proposer_client, node_id)
    assert sealed["effective_stage"] == "VERIFIED"
    assert sealed["redo_stack"]["depth"] == 0
    assert sealed["redo_stack"]["voided_tx_ids"] == []
    assert sealed["redo_stack"]["last_void_tx_id"] is None

    # Attempting to redo the sealed void_tx_id MUST be rejected (history never forks).
    sealed_attempt = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": void_tx_id,
            "reason_code": "LATE_APPEAL",
            "rationale": "Attempting to unseal truncated branch.",
        },
    )
    assert_error(sealed_attempt, 409, "INVALID_TRANSITION")


# ---------------------------------------------------------------------------
# 6. Non-rejecting MAX_VOID_DEPTH & max_voids_per_node (VOID_LIMIT_REACHED)
# ---------------------------------------------------------------------------


def test_max_void_depth_returns_void_limit_reached_without_rejecting(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Reaching MAX_VOID_DEPTH makes decision final without rejecting the node."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=2,
        max_voids_per_node=10,
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    _, ver = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver["tx_ids"][0])

    # Depth 1: Undo ver_tx_id -> PROPOSAL.
    _open_dispute(disputer_client, node_id, ver_tx_id)
    _, undo1 = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    void1_tx_id = str(undo1["tx_ids"][0])

    # Depth 2: Redo void1_tx_id -> VERIFIED (hits max_void_depth == 2).
    _open_dispute(disputer_client, node_id, void1_tx_id)
    _, redo2 = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert redo2["effective_stage"] == "VERIFIED"

    # Depth 3 attempt on ver_tx_id must fail with 409 VOID_LIMIT_REACHED
    # (either fast-fail on POST /disputes or on DISPUTE_REVIEW submit).
    third = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": ver_tx_id,
            "reason_code": "OVER_DEPTH",
            "rationale": "Exceeding max_void_depth.",
        },
    )
    if third.status == 409:
        assert_error(third, 409, "VOID_LIMIT_REACHED")
    else:
        assert third.status == 201, third.text()
        lease = claim_lease_ok(arbiter_client, "DISPUTE_REVIEW", direction_ids=[dir_id])
        sub = arbiter_client.post(
            f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
            json_body={
                "claim_token": lease["claim_token"],
                "verdict": "UPHOLD_ROLLBACK",
                "reason_code": "OVER_DEPTH",
                "adjudication_receipt": {},
            },
            idem_key=idempotency_key("depth3"),
        )
        assert_error(sub, 409, "VOID_LIMIT_REACHED")

    # CRITICAL: Node was NOT rejected — it remains VERIFIED and can reach ACCEPTED!
    assert _get_node(proposer_client, node_id)["effective_stage"] == "VERIFIED"
    advance_node_to_evidenced(dir_id, evidencer_client=evidencer_client)
    advance_node_to_accepted(dir_id, reviewer_client=reviewer_client)
    assert _get_node(proposer_client, node_id)["effective_stage"] == "ACCEPTED"


def test_max_voids_per_node_returns_void_limit_reached_without_rejecting(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Reaching max_voids_per_node blocks further rollbacks without rejecting node."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
        max_voids_per_node=2,
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])

    # Consume both lifetime voids via Undo -> Forward -> Undo.
    _, ver1 = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    _open_dispute(disputer_client, node_id, str(ver1["tx_ids"][0]))
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")

    _, ver2 = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    _open_dispute(disputer_client, node_id, str(ver2["tx_ids"][0]))
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")

    assert _get_node(proposer_client, node_id)["redo_stack"]["total_voids"] == 2

    # Advance forward once more -> total_voids is still 2 == max_voids_per_node.
    _, ver3 = advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # Opening a new dispute must fail fast with 409 VOID_LIMIT_REACHED.
    cap_resp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": str(ver3["tx_ids"][0]),
            "reason_code": "OVER_CAP",
            "rationale": "Exceeding lifetime max_voids_per_node.",
        },
    )
    assert_error(cap_resp, 409, "VOID_LIMIT_REACHED")

    # Node stays VERIFIED (never rejected by void limit).
    assert _get_node(proposer_client, node_id)["effective_stage"] == "VERIFIED"


# ---------------------------------------------------------------------------
# 7. Atomic Fraud Kill-Switch bypassing cooldown
# ---------------------------------------------------------------------------


def test_fraud_kill_switch_atomic_and_bypasses_cooldown(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """UPHOLD_KILL atomically appends TX_VOIDED + NODE_REJECTED bypassing cooldown."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=600.0,
    )
    dir_id = str(direction["direction_id"])

    # Case A: Direct UPHOLD_KILL on an ACCEPTED node with appeal_cooldown_sec=600s.
    accepted = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    node_id = str(accepted["node_id"])
    acc_tx_id = str(accepted["head_tx_id"])

    _open_dispute(
        disputer_client,
        node_id,
        acc_tx_id,
        reason_code="FABRICATED_DATA",
        rationale="Detected benchmark tampering.",
    )
    _, kill_res = _adjudicate_dispute(
        arbiter_client,
        dir_id,
        verdict="UPHOLD_KILL",
        reason_code="FRAUD_CONFIRMED",
    )
    assert kill_res["gate_outcome"] == "COMMIT"
    assert kill_res["dispute_status"] == "UPHELD_KILL"
    assert kill_res["effective_stage"] == "REJECTED"
    assert len(kill_res["tx_ids"]) == 2

    tombstoned = _get_node(proposer_client, node_id)
    assert tombstoned["effective_stage"] == "REJECTED"
    assert tombstoned["stage_deadline"] is None

    events = _get_events(proposer_client, node_id)
    assert events[-2]["kind"] == "TX_VOIDED"
    assert events[-2]["target_tx_id"] == acc_tx_id
    assert events[-1]["kind"] == "NODE_REJECTED"
    assert events[-1]["gate"] == "DISPUTE"
    assert events[-1]["reason_code"] == "FRAUD_CONFIRMED"

    # Case B: UPHOLD_KILL while node is ALREADY inside an active appeal cooldown.
    node_b = submit_proposal(proposer_client, dir_id)
    node_b_id = str(node_b["node_id"])
    _, ver_b = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    _, evid_b = advance_node_to_evidenced(dir_id, evidencer_client=evidencer_client)
    ver_b_tx = str(ver_b["tx_ids"][0])
    evid_b_tx = str(evid_b["tx_ids"][0])

    # Undo evid_b -> node_b is VERIFIED and actively in 600s appeal cooldown.
    _open_dispute(disputer_client, node_b_id, evid_b_tx)
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert _get_node(proposer_client, node_b_id)["cooldown_until"] is not None

    # Fraud Kill-Switch on ver_b MUST bypass cooldown immediately!
    _open_dispute(disputer_client, node_b_id, ver_b_tx, reason_code="FRAUD")
    _, kill_b = _adjudicate_dispute(
        arbiter_client, dir_id, verdict="UPHOLD_KILL", reason_code="KILL_IN_COOLDOWN"
    )
    assert kill_b["dispute_status"] == "UPHELD_KILL"
    assert kill_b["effective_stage"] == "REJECTED"
    assert _get_node(proposer_client, node_b_id)["effective_stage"] == "REJECTED"


# ---------------------------------------------------------------------------
# 8. 409 STAGE_INVALIDATED early abort on RENEW & SUBMIT mid-run
# ---------------------------------------------------------------------------


def test_stage_invalidated_early_abort_on_renew_and_submit(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Rolling back a stage mid-run returns 409 STAGE_INVALIDATED on RENEW & SUBMIT."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])
    _, ver = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver["tx_ids"][0])

    # Evidencer claims EVIDENCE_RUN pinned to ver_tx_id.
    evid_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        requested_ttl_sec=600.0,
    )
    assert evid_lease["pinned_tx_id"] == ver_tx_id

    # Mid-run: dispute overturns ver_tx_id back to PROPOSAL.
    _open_dispute(disputer_client, node_id, ver_tx_id)
    _, undo_res = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert undo_res["effective_stage"] == "PROPOSAL"

    # Runner heartbeat RENEW immediately receives 409 STAGE_INVALIDATED.
    renew_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{evid_lease['lease_id']}/renew",
        json_body={"claim_token": evid_lease["claim_token"], "extend_sec": 300.0},
    )
    assert_error(renew_resp, 409, "STAGE_INVALIDATED")

    # Runner SUBMIT with the invalidated pinned_tx_id also receives STAGE_INVALIDATED.
    meta = upload_blob(
        evidencer_client,
        json.dumps({"score": 0.5}).encode("utf-8"),
        media_type="application/json",
    )
    submit_resp = evidencer_client.post(
        f"{API_PREFIX}/leases/{evid_lease['lease_id']}/submit",
        json_body={
            "claim_token": evid_lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.5},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", meta)],
        },
        idem_key=idempotency_key("stale-submit"),
    )
    assert_error(submit_resp, 409, "STAGE_INVALIDATED")


# ---------------------------------------------------------------------------
# 9. Derived EXPIRED via --test-clock (no NODE_EXPIRED event, disputing rejected)
# ---------------------------------------------------------------------------


def test_derived_expired_no_event_and_disputing_expired_rejected(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """EXPIRED is purely derived (zero NODE_EXPIRED event) and cannot be disputed."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        stage_ttls={
            "proposal_sec": 60.0,
            "verified_sec": 120.0,
            "evidenced_sec": 180.0,
        },
    )
    dir_id = str(direction["direction_id"])

    # Node 1 expires in PROPOSAL.
    prop_node = submit_proposal(proposer_client, dir_id)
    prop_id = str(prop_node["node_id"])

    # Advance 61s -> Node 1 derives EXPIRED without appending any event.
    advance_clock(anon_client, 61.0)
    prop_after = _get_node(proposer_client, prop_id)
    assert prop_after["base_stage"] == "PROPOSAL"
    assert prop_after["effective_stage"] == "EXPIRED"

    prop_events = _get_events(proposer_client, prop_id)
    assert len(prop_events) == 1
    assert prop_events[0]["kind"] == "NODE_CREATED"

    # Filtered node listing agrees identically on derived effective_stage.
    exp_list = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        params={"stage": "EXPIRED"},
        auth=False,
    ).json_dict()["items"]
    assert [n["node_id"] for n in exp_list] == [prop_id]

    prop_list = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        params={"stage": "PROPOSAL"},
        auth=False,
    ).json_dict()["items"]
    assert prop_list == []

    # Lease claim returns 204 for expired PROPOSAL.
    assert (
        claim_lease(auditor_client, "SEMANTIC_AUDIT", direction_ids=[dir_id]).status
        == 204
    )

    # Node 2 advances to VERIFIED, then expires -> disputing it returns STAGE_EXPIRED.
    ver_node = submit_proposal(proposer_client, dir_id)
    ver_id = str(ver_node["node_id"])
    _, ver_sub = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx_id = str(ver_sub["tx_ids"][0])

    advance_clock(anon_client, 121.0)
    ver_after = _get_node(proposer_client, ver_id)
    assert ver_after["base_stage"] == "VERIFIED"
    assert ver_after["effective_stage"] == "EXPIRED"
    ver_events = _get_events(proposer_client, ver_id)
    assert all(e["kind"] != "NODE_EXPIRED" for e in ver_events)

    disp_expired = disputer_client.post(
        f"{API_PREFIX}/nodes/{ver_id}/disputes",
        json_body={
            "target_tx_id": ver_tx_id,
            "reason_code": "LATE_CHALLENGE",
            "rationale": "Trying to dispute an EXPIRED node.",
        },
    )
    assert_error(disp_expired, 409, "STAGE_EXPIRED")


# ---------------------------------------------------------------------------
# 10. Transitive TAINTED quarantine, PARENT_TAINTED, redo self-heal & permanence
# ---------------------------------------------------------------------------


def test_transitive_taint_quarantine_redo_self_heal_and_permanent_seal(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Undo quarantines descendants transitively; redo self-heals; re-accept seals."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
    )
    dir_id = str(direction["direction_id"])

    # Build 3-level structural lineage chain: A -> B -> C (all ACCEPTED).
    node_a = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        primary_score=0.70,
    )
    a_id = str(node_a["node_id"])
    a_acc_tx = str(node_a["head_tx_id"])

    node_b = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a_id, "parent_tx_id": a_acc_tx}],
        primary_score=0.80,
    )
    b_id = str(node_b["node_id"])
    b_acc_tx = str(node_b["head_tx_id"])

    node_c = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": b_id, "parent_tx_id": b_acc_tx}],
        primary_score=0.90,
    )
    c_id = str(node_c["node_id"])
    c_acc_tx = str(node_c["head_tx_id"])

    b_event_count_before = len(_get_events(proposer_client, b_id))
    c_event_count_before = len(_get_events(proposer_client, c_id))

    # Initially all 3 are untainted and in the frontier.
    for nid in (a_id, b_id, c_id):
        detail = _get_node(proposer_client, nid)
        assert detail["tainted"] is False
        assert detail["taint_report"] == {"tainted": False, "broken_pins": []}

    # --- Phase 1: Undo A's ACCEPTED tx -> B and C become transitively TAINTED ---
    _open_dispute(disputer_client, a_id, a_acc_tx, reason_code="CHECK_A")
    _, undo_a = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    void_a_tx = str(undo_a["tx_ids"][0])
    assert undo_a["effective_stage"] == "EVIDENCED"

    a_t1 = _get_node(proposer_client, a_id)
    b_t1 = _get_node(proposer_client, b_id)
    c_t1 = _get_node(proposer_client, c_id)
    assert a_t1["tainted"] is False
    assert b_t1["tainted"] is True
    assert c_t1["tainted"] is True
    assert any(
        bp["node_id"] == b_id
        and bp["parent_node_id"] == a_id
        and bp["parent_tx_id"] == a_acc_tx
        for bp in b_t1["taint_report"]["broken_pins"]
    )
    assert any(
        bp["parent_node_id"] == a_id and bp["parent_tx_id"] == a_acc_tx
        for bp in c_t1["taint_report"]["broken_pins"]
    )

    # Zero writes to descendant event logs!
    assert len(_get_events(proposer_client, b_id)) == b_event_count_before
    assert len(_get_events(proposer_client, c_id)) == c_event_count_before

    # Frontier and exclude_tainted=true omit B and C.
    frontier_t1 = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier", auth=False
    ).json_dict()["items"]
    assert frontier_t1 == []

    clean_nodes = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        params={"exclude_tainted": True},
        auth=False,
    ).json_dict()["items"]
    assert {n["node_id"] for n in clean_nodes} == {a_id}

    # --- Phase 2: Branching off TAINTED B or C fails with 409 PARENT_TAINTED ---
    bundle_meta = upload_blob(
        proposer_client, b"tainted-child-attempt", media_type="application/octet-stream"
    )
    bundle_ref = [make_artifact_ref("candidate_bundle", bundle_meta)]

    for parent_id, parent_tx in ((b_id, b_acc_tx), (c_id, c_acc_tx)):
        tainted_branch = proposer_client.post(
            f"{API_PREFIX}/directions/{dir_id}/nodes",
            json_body={
                "lineage_kind": "EXPLOIT",
                "parents": [{"parent_node_id": parent_id, "parent_tx_id": parent_tx}],
                "payload": {"claim": "branch off quarantined node"},
                "input_artifacts": bundle_ref,
            },
        )
        assert_error(tainted_branch, 409, "PARENT_TAINTED")

    # Stale pin on A itself (now EVIDENCED) fails with 409 PARENT_NOT_ACCEPTED.
    stale_a = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "EXPLOIT",
            "parents": [{"parent_node_id": a_id, "parent_tx_id": a_acc_tx}],
            "payload": {"claim": "stale parent pin"},
            "input_artifacts": bundle_ref,
        },
    )
    assert_error(stale_a, 409, "PARENT_NOT_ACCEPTED")

    # --- Phase 3: Redo void_a_tx -> B and C automatically self-heal! ---
    _open_dispute(disputer_client, a_id, void_a_tx, reason_code="REDO_A")
    _, redo_a = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert redo_a["effective_stage"] == "ACCEPTED"

    assert _get_node(proposer_client, b_id)["tainted"] is False
    assert _get_node(proposer_client, c_id)["tainted"] is False
    frontier_healed = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier", auth=False
    ).json_dict()["items"]
    assert {n["node_id"] for n in frontier_healed} == {a_id, b_id, c_id}

    # Branching off self-healed C now succeeds!
    healed_child = submit_proposal(
        proposer_client,
        dir_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": c_id, "parent_tx_id": c_acc_tx}],
    )
    assert healed_child["tainted"] is False

    # --- Phase 4: Undo A again, then re-accept A with a NEW tx_id (seal) ---
    _open_dispute(disputer_client, a_id, a_acc_tx, reason_code="UNDO_A_AGAIN")
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert _get_node(proposer_client, b_id)["tainted"] is True
    assert _get_node(proposer_client, c_id)["tainted"] is True

    _, new_acc = advance_node_to_accepted(dir_id, reviewer_client=reviewer_client)
    a_acc_tx_2 = str(new_acc["tx_ids"][0])
    assert a_acc_tx_2 != a_acc_tx

    # A is ACCEPTED and untainted, but B and C stay PERMANENTLY TAINTED!
    assert _get_node(proposer_client, a_id)["effective_stage"] == "ACCEPTED"
    assert _get_node(proposer_client, a_id)["tainted"] is False
    assert _get_node(proposer_client, b_id)["tainted"] is True
    assert _get_node(proposer_client, c_id)["tainted"] is True

    frontier_final = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier", auth=False
    ).json_dict()["items"]
    assert [n["node_id"] for n in frontier_final] == [a_id]

    # Branching off permanently tainted B still fails with PARENT_TAINTED,
    # whereas branching off A's new tx_id succeeds.
    still_tainted = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "EXPLOIT",
            "parents": [{"parent_node_id": b_id, "parent_tx_id": b_acc_tx}],
            "payload": {"claim": "still quarantined"},
            "input_artifacts": bundle_ref,
        },
    )
    assert_error(still_tainted, 409, "PARENT_TAINTED")

    fresh_branch = submit_proposal(
        proposer_client,
        dir_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a_id, "parent_tx_id": a_acc_tx_2}],
    )
    assert fresh_branch["tainted"] is False
