"""HTTP black-box conformance tests for Disputes, Rollback, Expiry, and Taint.

Covers Stage 2 (append-only `TX_VOIDED`, causal prefix pop, `appeal_cooldown_sec`
and `APPEAL_COOLDOWN_ACTIVE`, fresh TTL reset after cooldown, Truncate-on-Forward-
Progress seal, non-rejecting `MAX_VOID_DEPTH` and `max_voids_per_node` limits,
atomic Fraud Kill-Switch bypassing cooldown, pure derived `EXPIRED`, derived
transitive `TAINTED` quarantine / self-heal / permanent taint after seal, and
the decoupled Dispute Pool with optimistic forward progress + `exclude_disputed`)
and Stage 4.3 (`409 STAGE_INVALIDATED` early abort on `RENEW` / `SUBMIT`),
plus Section 6 Architectural Resolutions:
- Item 15: Transitive ancestor-rollback invalidation of stage-advancing leases
  on descendants while preserving `DISPUTE_REVIEW` leases (no resurrection on Redo).
- Item 16: Partial `PENDING` evidence attestation preservation across temporary
  ancestor quarantine vs. invalidation via `attempt_epoch` on own-stage rollback.
- Item 19: Lowering `max_voids_per_node` below historical void count supersedes
  all `OPEN` disputes (blocking `UPHOLD_ROLLBACK` and `UPHOLD_KILL`), invalidates
  active `DISPUTE_REVIEW` leases, preserves historical reads & forward progress,
  and never reopens `SUPERSEDED` disputes if raised later.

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
    get_clock,
    idempotency_key,
    make_artifact_ref,
    register_active_direction,
    submit_proposal,
    upload_blob,
)


def _get_node(
    client: ApiClient, node_id: str, *, auth: bool = False
) -> dict[str, object]:
    resp = client.get(f"{API_PREFIX}/nodes/{node_id}", auth=auth)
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
            **({"dismissal_kind": "GOOD_FAITH"} if verdict == "DISMISS" else {}),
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


def _accept_after_rollback(dir_id, first, second):
    _, pending = advance_node_to_accepted(dir_id, reviewer_client=first)
    assert pending["gate_outcome"] == "PENDING" and pending["tx_ids"] == []
    _, commit = advance_node_to_accepted(dir_id, reviewer_client=second)
    assert commit["effective_stage"] == "ACCEPTED"
    return commit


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
    assert not listed[0].get("opened_by")

    # GET /disputes/{dispute_id} matches.
    get_resp = disputer_client.get(f"{API_PREFIX}/disputes/{dispute_id}", auth=False)
    assert get_resp.status == 200, get_resp.text()
    assert get_resp.json_dict()["dispute_id"] == dispute_id
    assert not get_resp.json_dict().get("opened_by")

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
    disp_acc = _open_dispute(proposer_client, node1_id, tx_acc_1, reason_code="LATE")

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
    evidencer2_client: ApiClient,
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
    _, ver2 = advance_node_to_verified(dir_id, auditor_client=evidencer2_client)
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
    evidencer2_client: ApiClient,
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
    _accept_after_rollback(dir_id, reviewer_client, evidencer2_client)
    assert _get_node(proposer_client, node_id)["effective_stage"] == "ACCEPTED"


def test_max_voids_per_node_returns_void_limit_reached_without_rejecting(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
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

    _, ver2 = advance_node_to_verified(dir_id, auditor_client=evidencer2_client)
    _open_dispute(disputer_client, node_id, str(ver2["tx_ids"][0]))
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")

    assert _get_node(proposer_client, node_id)["redo_stack"]["total_voids"] == 2

    # Advance forward once more -> total_voids is still 2 == max_voids_per_node.
    _, ver3 = advance_node_to_verified(dir_id, auditor_client=evidencer3_client)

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
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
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

    new_acc = _accept_after_rollback(dir_id, evidencer2_client, evidencer3_client)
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


# ---------------------------------------------------------------------------
# 11. Item 15: Transitive lease invalidation on ancestor rollback
# ---------------------------------------------------------------------------


def test_item15_transitive_ancestor_rollback_invalidates_stage_leases_preserves_dispute(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Undo A invalidates stage-advancing leases on tainted descendants (C, D)
    permanently (even after Redo A before worker contact), while keeping
    descendant DISPUTE_REVIEW leases intact."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
        max_concurrent_leases=1,
    )
    dir_id = str(direction["direction_id"])

    # Build A (ACCEPTED) -> B (ACCEPTED) -> C (VERIFIED) and sibling D (PROPOSAL).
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

    node_c = submit_proposal(
        proposer_client,
        dir_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": b_id, "parent_tx_id": b_acc_tx}],
    )
    c_id = str(node_c["node_id"])
    _, c_ver = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    c_ver_tx = str(c_ver["tx_ids"][0])

    # Claim active EVIDENCE_RUN lease on C (stage-advancing lease).
    evid_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        requested_ttl_sec=600.0,
        worker_id="c-evidencer-original",
    )
    assert evid_lease["node_id"] == c_id
    assert evid_lease["pinned_tx_id"] == c_ver_tx

    # Sibling descendant D in PROPOSAL with an active SEMANTIC_AUDIT lease.
    node_d = submit_proposal(
        proposer_client,
        dir_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": b_id, "parent_tx_id": b_acc_tx}],
    )
    d_id = str(node_d["node_id"])
    sem_lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[dir_id],
        requested_ttl_sec=600.0,
        worker_id="d-auditor-original",
    )
    assert sem_lease["node_id"] == d_id

    # Open a dispute on descendant C and claim its DISPUTE_REVIEW lease BEFORE Undo A.
    # Clarification 1: DISPUTE_REVIEW leases on tainted descendants MUST stay intact.
    disp_c = _open_dispute(
        disputer_client,
        c_id,
        c_ver_tx,
        reason_code="DESCENDANT_REVIEW",
        rationale="Dispute on descendant C stays intact across ancestor rollback.",
    )
    disp_c_id = str(disp_c["dispute_id"])
    disp_c_lease = claim_lease_ok(
        arbiter_client,
        "DISPUTE_REVIEW",
        direction_ids=[dir_id],
        requested_ttl_sec=600.0,
        worker_id="arbiter-descendant-c",
    )
    assert disp_c_lease["dispute_id"] == disp_c_id

    # --- Step 1: Undo A (without C's or D's stage workers contacting the server) ---
    disp_a = _open_dispute(disputer_client, a_id, a_acc_tx, reason_code="UNDO_A_15")
    disp_a_id = str(disp_a["dispute_id"])
    disp_a_lease, undo_a = _adjudicate_dispute(
        arbiter_client,
        dir_id,
        verdict="UPHOLD_ROLLBACK",
        reason_code="UNDO_A_15",
        worker_id="arbiter-undo-a",
    )
    assert disp_a_lease["dispute_id"] == disp_a_id
    void_a_tx = str(undo_a["tx_ids"][0])

    # B, C, and D are transitively TAINTED.
    assert _get_node(proposer_client, b_id)["tainted"] is True
    assert _get_node(proposer_client, c_id)["tainted"] is True
    assert _get_node(proposer_client, d_id)["tainted"] is True

    # Descendant DISPUTE_REVIEW lease remains intact and renewable while C is tainted!
    disp_c_renew = arbiter_client.post(
        f"{API_PREFIX}/leases/{disp_c_lease['lease_id']}/renew",
        json_body={"claim_token": disp_c_lease["claim_token"], "extend_sec": 300.0},
    )
    assert disp_c_renew.status == 200, (
        f"Expected descendant DISPUTE_REVIEW lease to stay intact while tainted, "
        f"got {disp_c_renew.status}: {disp_c_renew.text()}"
    )

    # --- Step 2: Redo A BEFORE C's or D's stage workers contact the server ---
    disp_redo = _open_dispute(disputer_client, a_id, void_a_tx, reason_code="REDO_A_15")
    disp_redo_lease, redo_a = _adjudicate_dispute(
        arbiter_client,
        dir_id,
        verdict="UPHOLD_ROLLBACK",
        reason_code="REDO_A_15",
        worker_id="arbiter-redo-a",
    )
    assert disp_redo_lease["dispute_id"] == disp_redo["dispute_id"]
    assert redo_a["effective_stage"] == "ACCEPTED"

    # C and D are healthy again, with C's own pinned_tx_id and total_voids unchanged.
    c_healed = _get_node(proposer_client, c_id)
    assert c_healed["tainted"] is False
    assert c_healed["effective_stage"] == "VERIFIED"
    assert c_healed["head_tx_id"] == c_ver_tx
    assert c_healed["redo_stack"]["total_voids"] == 0
    assert _get_node(proposer_client, d_id)["tainted"] is False

    # --- Step 3: Original stage-advancing leases remain PERMANENTLY invalidated ---
    evid_renew = evidencer_client.post(
        f"{API_PREFIX}/leases/{evid_lease['lease_id']}/renew",
        json_body={"claim_token": evid_lease["claim_token"], "extend_sec": 300.0},
    )
    assert_error(evid_renew, 409, "STAGE_INVALIDATED")

    log_meta = upload_blob(
        evidencer_client,
        json.dumps({"score": 0.88}).encode("utf-8"),
        media_type="application/json",
    )
    evid_submit = evidencer_client.post(
        f"{API_PREFIX}/leases/{evid_lease['lease_id']}/submit",
        json_body={
            "claim_token": evid_lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.88},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        },
        idem_key=idempotency_key("stale-c-evid"),
    )
    assert_error(evid_submit, 409, "STAGE_INVALIDATED")

    sem_renew = auditor_client.post(
        f"{API_PREFIX}/leases/{sem_lease['lease_id']}/renew",
        json_body={"claim_token": sem_lease["claim_token"], "extend_sec": 300.0},
    )
    assert_error(sem_renew, 409, "STAGE_INVALIDATED")

    # Descendant DISPUTE_REVIEW lease on C STILL completes cleanly with DISMISS.
    disp_c_dismiss = arbiter_client.post(
        f"{API_PREFIX}/leases/{disp_c_lease['lease_id']}/submit",
        json_body={
            "claim_token": disp_c_lease["claim_token"],
            "verdict": "DISMISS",
            "dismissal_kind": "GOOD_FAITH",
            "reason_code": "STILL_VALID_AFTER_ANCESTOR_UNDO_REDO",
            "adjudication_receipt": {"ok": True},
        },
        idem_key=idempotency_key("dismiss-c-after-redo"),
    )
    assert disp_c_dismiss.status == 200, disp_c_dismiss.text()
    assert disp_c_dismiss.json_dict()["dispute_status"] == "DISMISSED"

    # --- Step 4: A fresh EVIDENCE_RUN claim on healthy C succeeds and commits ---
    fresh_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="c-evidencer-fresh",
    )
    assert fresh_lease["node_id"] == c_id
    assert fresh_lease["lease_id"] != evid_lease["lease_id"]

    fresh_submit = evidencer_client.post(
        f"{API_PREFIX}/leases/{fresh_lease['lease_id']}/submit",
        json_body={
            "claim_token": fresh_lease["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.92},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", log_meta)],
        },
        idem_key=idempotency_key("fresh-c-evid"),
    )
    assert fresh_submit.status == 200, fresh_submit.text()
    assert fresh_submit.json_dict()["gate_outcome"] == "COMMIT"
    assert fresh_submit.json_dict()["effective_stage"] == "EVIDENCED"


# ---------------------------------------------------------------------------
# 12. Item 16: Partial evidence preservation during temporary ancestor taint
# ---------------------------------------------------------------------------


def test_item16_partial_evidence_preserved_across_quarantine_and_reset_on_own_rollback(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Temporary ancestor quarantine preserves 2/3 PENDING attestations while
    invalidating the 3rd active lease, blocking new claims, and ticking
    stage_deadline; ancestor Redo resumes quorum with 1 more distinct Evidencer;
    own-stage rollback invalidates partial attestations via attempt_epoch."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        required_evidence_count=3,
        max_concurrent_leases=3,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
        stage_ttls={
            "proposal_sec": 3600.0,
            "verified_sec": 600.0,
            "evidenced_sec": 3600.0,
        },
    )
    dir_id = str(direction["direction_id"])

    # Create ACCEPTED ancestor A under required_evidence_count=3.
    node_a = submit_proposal(proposer_client, dir_id)
    a_id = str(node_a["node_id"])
    advance_node_to_verified(dir_id, auditor_client=auditor_client)
    _, a_e1 = advance_node_to_evidenced(
        dir_id, evidencer_client=evidencer_client, primary_score=0.71, worker_id="a-e1"
    )
    assert a_e1["gate_outcome"] == "PENDING"
    _, a_e2 = advance_node_to_evidenced(
        dir_id, evidencer_client=evidencer2_client, primary_score=0.72, worker_id="a-e2"
    )
    assert a_e2["gate_outcome"] == "PENDING"
    _, a_e3 = advance_node_to_evidenced(
        dir_id, evidencer_client=evidencer3_client, primary_score=0.73, worker_id="a-e3"
    )
    assert a_e3["gate_outcome"] == "COMMIT"
    _, a_acc = advance_node_to_accepted(dir_id, reviewer_client=reviewer_client)
    a_acc_tx = str(a_acc["tx_ids"][0])

    # Create descendant B -> VERIFIED.
    node_b = submit_proposal(
        proposer_client,
        dir_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a_id, "parent_tx_id": a_acc_tx}],
    )
    b_id = str(node_b["node_id"])
    advance_node_to_verified(dir_id, auditor_client=auditor_client)
    b_deadline_before = float(_get_node(proposer_client, b_id)["stage_deadline"])

    # Commit 2 PENDING attestations on B (Evidencer 1 and Evidencer 2).
    _, b_p1 = advance_node_to_evidenced(
        dir_id, evidencer_client=evidencer_client, primary_score=0.81, worker_id="b-e1"
    )
    assert b_p1["gate_outcome"] == "PENDING"
    assert b_p1["effective_stage"] == "VERIFIED"

    _, b_p2 = advance_node_to_evidenced(
        dir_id, evidencer_client=evidencer2_client, primary_score=0.82, worker_id="b-e2"
    )
    assert b_p2["gate_outcome"] == "PENDING"
    assert b_p2["effective_stage"] == "VERIFIED"

    b_before_undo = _get_node(admin_client, b_id, auth=True)
    preserved_ids = {
        a["attestation_id"] for a in b_before_undo["evidence_attestations"]
    }
    assert len(preserved_ids) == 2
    assert _get_node(evidencer3_client, b_id, auth=True)["evidence_attestations"] == []

    # Evidencer 3 claims an active 3rd EVIDENCE_RUN lease (not yet submitted).
    lease3 = claim_lease_ok(
        evidencer3_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        requested_ttl_sec=400.0,
        worker_id="b-e3-active",
    )
    assert lease3["node_id"] == b_id

    # --- Undo ancestor A -> quarantine B ---
    _open_dispute(disputer_client, a_id, a_acc_tx, reason_code="UNDO_A_16")
    _, undo_a = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    void_a_tx = str(undo_a["tx_ids"][0])

    # Active 3rd lease is invalidated (409 STAGE_INVALIDATED on RENEW & SUBMIT).
    l3_renew = evidencer3_client.post(
        f"{API_PREFIX}/leases/{lease3['lease_id']}/renew",
        json_body={"claim_token": lease3["claim_token"], "extend_sec": 200.0},
    )
    assert_error(l3_renew, 409, "STAGE_INVALIDATED")

    l3_meta = upload_blob(
        evidencer3_client,
        json.dumps({"score": 0.83}).encode("utf-8"),
        media_type="application/json",
    )
    l3_submit = evidencer3_client.post(
        f"{API_PREFIX}/leases/{lease3['lease_id']}/submit",
        json_body={
            "claim_token": lease3["claim_token"],
            "evidence_payload": {
                "metrics": {"primary_score": 0.83},
                "status": "OK",
                "failure_reason": None,
            },
            "output_artifacts": [make_artifact_ref("evidence_log", l3_meta)],
        },
        idem_key=idempotency_key("b-e3-stale"),
    )
    assert_error(l3_submit, 409, "STAGE_INVALIDATED")

    # New claims on B are blocked while tainted (204 No Content).
    blocked_claim = claim_lease(
        evidencer3_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="b-e3-tainted-retry",
    )
    assert blocked_claim.status == 204, blocked_claim.text()

    # stage_deadline keeps ticking during quarantine (neither paused nor extended).
    advance_clock(anon_client, 120.0)
    b_tainted = _get_node(admin_client, b_id, auth=True)
    assert b_tainted["tainted"] is True
    assert b_tainted["effective_stage"] == "VERIFIED"
    assert float(b_tainted["stage_deadline"]) == pytest.approx(
        b_deadline_before, abs=1e-3
    )
    assert {
        a["attestation_id"] for a in b_tainted["evidence_attestations"]
    } == preserved_ids

    # --- Redo ancestor A before stage_deadline expiry ---
    _open_dispute(disputer_client, a_id, void_a_tx, reason_code="REDO_A_16")
    _, redo_a = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert redo_a["effective_stage"] == "ACCEPTED"

    b_healed = _get_node(admin_client, b_id, auth=True)
    assert b_healed["tainted"] is False
    assert b_healed["effective_stage"] == "VERIFIED"
    assert float(b_healed["stage_deadline"]) == pytest.approx(
        b_deadline_before, abs=1e-3
    )
    assert {
        a["attestation_id"] for a in b_healed["evidence_attestations"]
    } == preserved_ids

    # Original 2 contributors remain excluded from reclaiming the same attempt.
    for prior_client, label in (
        (evidencer_client, "b-e1-reclaim"),
        (evidencer2_client, "b-e2-reclaim"),
    ):
        reclaim = claim_lease(
            prior_client,
            "EVIDENCE_RUN",
            direction_ids=[dir_id],
            worker_id=label,
        )
        assert reclaim.status == 204, (
            f"Expected prior contributor {label} to be excluded from reclaiming "
            f"the same attempt (204), got {reclaim.status}: {reclaim.text()}"
        )

    # 1 additional distinct Evidencer (Evidencer 3) claims fresh lease & commits quorum.
    fresh_lease3, b_commit = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer3_client,
        primary_score=0.83,
        worker_id="b-e3-fresh",
    )
    assert fresh_lease3["node_id"] == b_id
    assert fresh_lease3["lease_id"] != lease3["lease_id"]
    assert b_commit["gate_outcome"] == "COMMIT"
    assert b_commit["effective_stage"] == "EVIDENCED"
    assert len(b_commit["tx_ids"]) == 1

    b_evidenced = _get_node(proposer_client, b_id)
    assert b_evidenced["effective_stage"] == "EVIDENCED"
    assert len(b_evidenced["evidence_attestations"]) == 3
    assert preserved_ids.issubset(
        {a["attestation_id"] for a in b_evidenced["evidence_attestations"]}
    )

    # --- Own-stage rollback invalidates partial attestations via attempt_epoch ---
    node_d = submit_proposal(proposer_client, dir_id)
    d_id = str(node_d["node_id"])
    _, d_ver1 = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    d_ver1_tx = str(d_ver1["tx_ids"][0])

    # Evidencer 1 commits 1 PENDING attestation on D's first VERIFIED attempt.
    _, d_old_p1 = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer_client,
        primary_score=0.60,
        worker_id="d-old-1",
    )
    assert d_old_p1["gate_outcome"] == "PENDING"
    d_atts_before = _get_node(admin_client, d_id, auth=True)["evidence_attestations"]
    assert len(d_atts_before) == 1
    old_att_id = d_atts_before[0]["attestation_id"]
    old_epoch = d_atts_before[0].get("attempt_epoch")

    # Roll back D's own VERIFIED transition -> PROPOSAL, then re-verify D.
    _open_dispute(disputer_client, d_id, d_ver1_tx, reason_code="OWN_STAGE_ROLLBACK")
    _, d_undo = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert d_undo["effective_stage"] == "PROPOSAL"

    _, d_ver2 = advance_node_to_verified(dir_id, auditor_client=reviewer_client)
    assert d_ver2["effective_stage"] == "VERIFIED"
    assert str(d_ver2["tx_ids"][0]) != d_ver1_tx

    # Evidencer 1 CAN contribute again on the new attempt (old attestation invalidated),
    # and 2 new attestations stay PENDING (proving the old 1 is NOT counted toward k=3).
    _, d_new_1 = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer_client,
        primary_score=0.65,
        worker_id="d-new-1",
    )
    assert d_new_1["gate_outcome"] == "PENDING"
    assert d_new_1["effective_stage"] == "VERIFIED"

    _, d_new_2 = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer2_client,
        primary_score=0.66,
        worker_id="d-new-2",
    )
    assert d_new_2["gate_outcome"] == "PENDING"
    assert d_new_2["effective_stage"] == "VERIFIED"

    _, d_new_3 = advance_node_to_evidenced(
        dir_id,
        evidencer_client=evidencer3_client,
        primary_score=0.67,
        worker_id="d-new-3",
    )
    assert d_new_3["gate_outcome"] == "COMMIT"
    assert d_new_3["effective_stage"] == "EVIDENCED"

    d_after = _get_node(proposer_client, d_id)
    new_atts = d_after["evidence_attestations"]
    assert len(new_atts) == 3
    assert old_att_id not in {a["attestation_id"] for a in new_atts}
    if old_epoch is not None:
        assert all(
            isinstance(a.get("attempt_epoch"), int)
            and int(a["attempt_epoch"]) > int(old_epoch)
            for a in new_atts
        )


# ---------------------------------------------------------------------------
# 13. Item 19: Lowering max_voids_per_node below historical void count
# ---------------------------------------------------------------------------


def test_item19_lowering_max_voids_supersedes_open_disputes_and_preserves_history(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
) -> None:
    """Lowering max_voids_per_node below historical voids keeps reads & forward
    progress valid, transitions ALL OPEN disputes to SUPERSEDED (blocking both
    UPHOLD_ROLLBACK and UPHOLD_KILL), invalidates DISPUTE_REVIEW leases, blocks
    new disputes with VOID_LIMIT_REACHED, and raising cap never reopens SUPERSEDED."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        max_void_depth=5,
        max_voids_per_node=5,
        max_concurrent_leases=1,
    )
    dir_id = str(direction["direction_id"])
    created = submit_proposal(proposer_client, dir_id)
    node_id = str(created["node_id"])

    # Accumulate 2 historical voids: VERIFIED -> Undo -> VERIFIED -> Undo -> VERIFIED.
    _, ver1 = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    _open_dispute(disputer_client, node_id, str(ver1["tx_ids"][0]))
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")

    _, ver2 = advance_node_to_verified(dir_id, auditor_client=evidencer2_client)
    _open_dispute(disputer_client, node_id, str(ver2["tx_ids"][0]))
    _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")

    _, ver3 = advance_node_to_verified(dir_id, auditor_client=evidencer3_client)
    ver3_tx = str(ver3["tx_ids"][0])

    before_patch = _get_node(proposer_client, node_id)
    assert before_patch["effective_stage"] == "VERIFIED"
    assert before_patch["redo_stack"]["total_voids"] == 2
    events_before_patch = _get_events(proposer_client, node_id)

    # Open another eligible dispute while cap is 5 and claim its DISPUTE_REVIEW lease.
    disp = _open_dispute(
        disputer_client,
        node_id,
        ver3_tx,
        reason_code="PRE_CAP_LOWER",
        rationale="Eligible while max_voids_per_node == 5.",
    )
    disp_id = str(disp["dispute_id"])
    disp_lease = claim_lease_ok(
        arbiter_client,
        "DISPUTE_REVIEW",
        direction_ids=[dir_id],
        requested_ttl_sec=600.0,
        worker_id="arbiter-item19",
    )
    assert disp_lease["dispute_id"] == disp_id

    # Lower max_voids_per_node below historical void count (2 -> cap 1).
    lower_resp = admin_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={"max_voids_per_node": 1},
    )
    assert lower_resp.status == 200, lower_resp.text()
    assert lower_resp.json_dict()["max_voids_per_node"] == 1

    # 1. Historical reads (GET /nodes/{id} & /events) remain valid and intact.
    after_lower = _get_node(proposer_client, node_id)
    assert after_lower["effective_stage"] == "VERIFIED"
    assert after_lower["redo_stack"]["total_voids"] == 2
    assert after_lower["disputes"] == {"open_count": 0, "contested_tx_ids": []}
    assert _get_events(proposer_client, node_id) == events_before_patch

    # 2. Previously OPEN dispute immediately transitioned to SUPERSEDED.
    disp_after = disputer_client.get(
        f"{API_PREFIX}/disputes/{disp_id}", auth=False
    ).json_dict()
    assert disp_after["status"] == "SUPERSEDED"

    # 3. Active DISPUTE_REVIEW lease is invalidated (409 STAGE_INVALIDATED),
    #    blocking RENEW, UPHOLD_ROLLBACK, and UPHOLD_KILL uniformly (Clarification 3).
    renew_resp = arbiter_client.post(
        f"{API_PREFIX}/leases/{disp_lease['lease_id']}/renew",
        json_body={"claim_token": disp_lease["claim_token"], "extend_sec": 300.0},
    )
    assert_error(renew_resp, 409, "STAGE_INVALIDATED")

    for verdict in ("UPHOLD_ROLLBACK", "UPHOLD_KILL"):
        sub_resp = arbiter_client.post(
            f"{API_PREFIX}/leases/{disp_lease['lease_id']}/submit",
            json_body={
                "claim_token": disp_lease["claim_token"],
                "verdict": verdict,
                "reason_code": f"BLOCKED_{verdict}",
                "adjudication_receipt": {"verdict": verdict},
            },
            idem_key=idempotency_key(f"item19-{verdict.lower()}"),
        )
        assert_error(sub_resp, 409, "STAGE_INVALIDATED")

    # Node was NOT rolled back or killed.
    assert _get_node(proposer_client, node_id)["effective_stage"] == "VERIFIED"

    # 4. Opening any new dispute on this node fails with 409 VOID_LIMIT_REACHED.
    new_disp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": ver3_tx,
            "reason_code": "POST_CAP_LOWER",
            "rationale": "Should be blocked by lowered max_voids_per_node.",
        },
    )
    assert_error(new_disp, 409, "VOID_LIMIT_REACHED")

    # 5. Raising cap later does NOT reopen the SUPERSEDED dispute.
    raise_resp = admin_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={"max_voids_per_node": 5},
    )
    assert raise_resp.status == 200, raise_resp.text()
    assert raise_resp.json_dict()["max_voids_per_node"] == 5

    disp_still_superseded = disputer_client.get(
        f"{API_PREFIX}/disputes/{disp_id}", auth=False
    ).json_dict()
    assert disp_still_superseded["status"] == "SUPERSEDED"
    assert (
        claim_lease(arbiter_client, "DISPUTE_REVIEW", direction_ids=[dir_id]).status
        == 204
    )

    # 6. Lower cap back below historical count (1 < 2) and verify valid forward
    #    progress (VERIFIED -> EVIDENCED -> ACCEPTED) still succeeds!
    relower_resp = admin_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={"max_voids_per_node": 1},
    )
    assert relower_resp.status == 200, relower_resp.text()

    advance_node_to_evidenced(dir_id, evidencer_client=evidencer_client)
    acc_res = _accept_after_rollback(dir_id, reviewer_client, evidencer3_client)
    assert acc_res["effective_stage"] == "ACCEPTED"

    final_node = _get_node(proposer_client, node_id)
    assert final_node["effective_stage"] == "ACCEPTED"
    assert final_node["redo_stack"]["total_voids"] == 2

    # Voiding the newly ACCEPTED tx while cap=1 still fails with 409 VOID_LIMIT_REACHED.
    post_acc_disp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": str(final_node["head_tx_id"]),
            "reason_code": "STILL_CAPPED",
            "rationale": "Lifetime voids (2) still exceed current cap (1).",
        },
    )
    assert_error(post_acc_disp, 409, "VOID_LIMIT_REACHED")


# ---------------------------------------------------------------------------
# 11. Adversarial Review Regressions (H1, A2, M1)
# ---------------------------------------------------------------------------


def test_h1_nested_rollback_redo_preserves_outer_appeal_cooldown(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
) -> None:
    """H1: undo(acc) -> undo(evid) -> redo(evid) must NOT erase acc's cooldown."""
    direction = register_active_direction(
        admin_client,
        appeal_cooldown_sec=600.0,
        stage_ttls={
            "proposal_sec": 3600.0,
            "verified_sec": 3600.0,
            "evidenced_sec": 3600.0,
        },
    )
    dir_id = str(direction["direction_id"])
    node = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    node_id = str(node["node_id"])
    ev_tx = str(node["active_chain"][2]["tx_id"])
    acc_tx = str(node["active_chain"][3]["tx_id"])

    # t+0: Undo acceptance -> EVIDENCED, cooldown_until = t+600
    _open_dispute(disputer_client, node_id, acc_tx, reason_code="H1_UNDO_ACC")
    _, undo1 = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert undo1["effective_stage"] == "EVIDENCED"

    # t+1: Undo evidence -> VERIFIED, cooldown_until = t+601
    advance_clock(anon_client, 1.0)
    _open_dispute(disputer_client, node_id, ev_tx, reason_code="H1_UNDO_EV")
    _, undo2 = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert undo2["effective_stage"] == "VERIFIED"
    undo2_tx = str(undo2["tx_ids"][0])

    # t+2: Redo second undo -> EVIDENCED; outer appeal cooldown MUST still hold!
    advance_clock(anon_client, 1.0)
    _open_dispute(disputer_client, node_id, undo2_tx, reason_code="H1_REDO_EV")
    _, redo2 = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert redo2["effective_stage"] == "EVIDENCED"

    # t+3: Claiming ACCEPTANCE_REVIEW MUST remain blocked (204) by outer cooldown.
    advance_clock(anon_client, 1.0)
    after_nested = _get_node(proposer_client, node_id)
    assert after_nested["cooldown_until"] is not None
    blocked = claim_lease(
        evidencer2_client,
        "ACCEPTANCE_REVIEW",
        direction_ids=[dir_id],
        worker_id="h1-early-reviewer",
    )
    assert blocked.status == 204, blocked.text()

    # After the 600s outer cooldown elapses, fresh acceptance succeeds.
    advance_clock(anon_client, 600.0)
    acc_res = _accept_after_rollback(dir_id, evidencer2_client, evidencer3_client)
    assert acc_res["effective_stage"] == "ACCEPTED"


def test_a2_uphold_kill_works_on_accepted_but_rejected_on_redo_target(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """A2: UPHOLD_KILL works targeting ACCEPTED (tainting children), not Redo."""
    direction = register_active_direction(admin_client, appeal_cooldown_sec=60.0)
    dir_id = str(direction["direction_id"])

    # 1. Killing an ACCEPTED node directly pops tx_accepted and taints descendants.
    parent = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    p_id = str(parent["node_id"])
    p_acc_tx = str(parent["head_tx_id"])
    child = submit_proposal(
        proposer_client,
        dir_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": p_id, "parent_tx_id": p_acc_tx}],
    )
    c_id = str(child["node_id"])

    _open_dispute(disputer_client, p_id, p_acc_tx, reason_code="A2_FRAUD")
    _, kill_res = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_KILL")
    assert kill_res["effective_stage"] == "REJECTED"
    assert _get_node(proposer_client, c_id)["tainted"] is True

    # 2. On a second ACCEPTED node, undo acceptance, open a Redo dispute on tx_void,
    #    and verify UPHOLD_KILL on that Redo dispute returns 409 INVALID_TRANSITION.
    node2 = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    n2_id = str(node2["node_id"])
    n2_acc_tx = str(node2["head_tx_id"])

    _open_dispute(disputer_client, n2_id, n2_acc_tx, reason_code="A2_UNDO")
    _, undo_res = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    undo_tx = str(undo_res["tx_ids"][0])

    _open_dispute(disputer_client, n2_id, undo_tx, reason_code="A2_APPEAL_REDO")
    d_lease = claim_lease_ok(
        arbiter_client,
        "DISPUTE_REVIEW",
        direction_ids=[dir_id],
        worker_id="a2-arbiter",
    )
    bad_kill = arbiter_client.post(
        f"{API_PREFIX}/leases/{d_lease['lease_id']}/submit",
        json_body={
            "claim_token": d_lease["claim_token"],
            "verdict": "UPHOLD_KILL",
            "reason_code": "INVALID_REDO_KILL",
            "adjudication_receipt": {"note": "Cannot kill via Redo restoring ACCEPTED"},
        },
        idem_key=idempotency_key("a2-bad-kill"),
    )
    assert_error(bad_kill, 409, "INVALID_TRANSITION")

    # Resolving the same Redo dispute via UPHOLD_ROLLBACK (Redo) succeeds cleanly.
    ok_redo = arbiter_client.post(
        f"{API_PREFIX}/leases/{d_lease['lease_id']}/submit",
        json_body={
            "claim_token": d_lease["claim_token"],
            "verdict": "UPHOLD_ROLLBACK",
            "reason_code": "A2_REDO_OK",
            "adjudication_receipt": {"note": "Restore ACCEPTED"},
        },
        idem_key=idempotency_key("a2-ok-redo"),
    )
    assert ok_redo.status == 200, ok_redo.text()
    assert ok_redo.json_dict()["effective_stage"] == "ACCEPTED"


def test_stage_rollback_does_not_inherit_client_retry_hint(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
    evidencer2_client: ApiClient,
) -> None:
    """Client retry hints cannot delay a new attempt after rollback."""
    direction = register_active_direction(admin_client, appeal_cooldown_sec=0.0)
    dir_id = str(direction["direction_id"])
    node = submit_proposal(proposer_client, dir_id)
    node_id = str(node["node_id"])

    _, ver_res = advance_node_to_verified(dir_id, auditor_client=auditor_client)
    ver_tx = str(ver_res["tx_ids"][0])

    # Client hints cannot impose backoff on other workers (§13 P0).
    ev_lease = claim_lease_ok(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="m1-ev-backoff",
    )
    rel = evidencer_client.post(
        f"{API_PREFIX}/leases/{ev_lease['lease_id']}/release",
        json_body={
            "claim_token": ev_lease["claim_token"],
            "reason": "host_gpu_oom",
            "retry_after_sec": 600.0,
        },
    )
    assert rel.status == 200, rel.text()
    assert rel.json_dict()["available_at"] == get_clock(anon_client)["now"]

    # Roll back VERIFIED -> PROPOSAL and re-verify as a brand-new attempt at t+5s.
    _open_dispute(disputer_client, node_id, ver_tx, reason_code="M1_UNDO_VER")
    _, undo_ver = _adjudicate_dispute(arbiter_client, dir_id, verdict="UPHOLD_ROLLBACK")
    assert undo_ver["effective_stage"] == "PROPOSAL"

    advance_clock(anon_client, 5.0)
    _, ver2 = advance_node_to_verified(dir_id, auditor_client=evidencer2_client)
    assert ver2["effective_stage"] == "VERIFIED"

    # Fresh VERIFIED attempt MUST be immediately claimable (old 600s backoff cleared).
    fresh_claim = claim_lease(
        evidencer_client,
        "EVIDENCE_RUN",
        direction_ids=[dir_id],
        worker_id="m1-ev-fresh",
    )
    assert fresh_claim.status == 200, fresh_claim.text()
    assert fresh_claim.json_dict()["node_id"] == node_id
