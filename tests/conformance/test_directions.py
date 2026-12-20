"""HTTP black-box conformance tests for Research Directions (`/api/v1/directions`).

Covers Stage 1.3 (`runner_type` openness), Stage 3.1 (lifecycle transitions,
strict semantic/execution immutability, prospective-only operational `PATCH
/config`), Stage 4.2 (`REVIEWER_LEASE`-only Acceptance Gate), and Stage 5.1/5.2
wire schemas & idempotency.

Zero imports from `src/avgrs` are permitted.
"""

from __future__ import annotations

import pytest

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    assert_error,
    idempotency_key,
    make_direction_payload,
    register_active_direction,
    submit_proposal,
    unique_id,
)


def test_direction_create_approve_archive_lifecycle(
    admin_client: ApiClient,
    proposer_client: ApiClient,
) -> None:
    """PENDING_APPROVAL -> ACTIVE -> ARCHIVED enforces proposal gating & permanence."""
    payload = make_direction_payload(
        title="Continual Learning Direction",
        description="Initial description",
    )
    create_resp = proposer_client.post(f"{API_PREFIX}/directions", json_body=payload)
    assert create_resp.status == 201, create_resp.text()
    created = create_resp.json_dict()
    dir_id = created["direction_id"]
    assert dir_id == payload["direction_id"]
    assert created["title"] == payload["title"]
    assert created["status"] in ("PENDING_APPROVAL", "ACTIVE")
    assert created["acceptance_criteria"]["mode"] == "REVIEWER_LEASE"
    assert isinstance(created["created_at"], (int, float))
    assert isinstance(created["updated_at"], (int, float))
    assert isinstance(created["created_by"], str) and created["created_by"]

    # If the server starts Directions in PENDING_APPROVAL, proposals must be blocked
    # until an admin approves the Direction into ACTIVE.
    if created["status"] == "PENDING_APPROVAL":
        blocked = proposer_client.post(
            f"{API_PREFIX}/directions/{dir_id}/nodes",
            json_body={
                "lineage_kind": "NOVEL",
                "parents": [],
                "payload": {"claim": "too early"},
                "input_artifacts": [],
            },
        )
        assert_error(blocked, 409, "DIRECTION_NOT_ACTIVE")

        approve_resp = admin_client.post(
            f"{API_PREFIX}/directions/{dir_id}/approve",
            json_body={"reason": "rubric and runner verified"},
        )
        assert approve_resp.status == 200, approve_resp.text()
        approved = approve_resp.json_dict()
        assert approved["status"] == "ACTIVE"

    # Once ACTIVE, a proposal can be submitted and read back.
    node = submit_proposal(proposer_client, dir_id)
    node_id = node["node_id"]
    bundle_sha = node["input_artifacts"][0]["sha256"]

    # Archive the ACTIVE Direction.
    archive_resp = admin_client.post(
        f"{API_PREFIX}/directions/{dir_id}/archive",
        json_body={"reason": "superseded by newer benchmark"},
    )
    assert archive_resp.status == 200, archive_resp.text()
    archived = archive_resp.json_dict()
    assert archived["status"] == "ARCHIVED"

    # ARCHIVED blocks new proposals with 409 DIRECTION_NOT_ACTIVE.
    post_archive = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "after archive"},
            "input_artifacts": node["input_artifacts"],
        },
    )
    assert_error(post_archive, 409, "DIRECTION_NOT_ACTIVE")

    # Historical Direction, node, and artifact remain permanently readable.
    get_dir = proposer_client.get(f"{API_PREFIX}/directions/{dir_id}", auth=False)
    assert get_dir.status == 200, get_dir.text()
    assert get_dir.json_dict()["status"] == "ARCHIVED"

    get_node = proposer_client.get(f"{API_PREFIX}/nodes/{node_id}", auth=False)
    assert get_node.status == 200, get_node.text()
    assert get_node.json_dict()["node_id"] == node_id

    get_blob = proposer_client.get(f"{API_PREFIX}/artifacts/{bundle_sha}", auth=False)
    assert get_blob.status == 200, get_blob.text()

    # Invalid lifecycle transitions from ARCHIVED return 409 INVALID_TRANSITION.
    reapprove = admin_client.post(
        f"{API_PREFIX}/directions/{dir_id}/approve",
        json_body={},
    )
    assert_error(reapprove, 409, "INVALID_TRANSITION")


def test_direction_deny_lifecycle(
    admin_client: ApiClient,
    proposer_client: ApiClient,
) -> None:
    """PENDING_APPROVAL -> DENIED blocks proposals and further approval."""
    payload = make_direction_payload(title="Denied Direction")
    create_resp = proposer_client.post(f"{API_PREFIX}/directions", json_body=payload)
    assert create_resp.status == 201, create_resp.text()
    created = create_resp.json_dict()
    dir_id = created["direction_id"]

    if created["status"] != "PENDING_APPROVAL":
        # If deployment runs in auto-approve mode, denying an ACTIVE direction must
        # fail with 409 INVALID_TRANSITION.
        deny_active = admin_client.post(
            f"{API_PREFIX}/directions/{dir_id}/deny",
            json_body={"reason": "cannot deny active"},
        )
        assert_error(deny_active, 409, "INVALID_TRANSITION")
        return

    deny_resp = admin_client.post(
        f"{API_PREFIX}/directions/{dir_id}/deny",
        json_body={"reason": "unsafe execution profile"},
    )
    assert deny_resp.status == 200, deny_resp.text()
    assert deny_resp.json_dict()["status"] == "DENIED"

    # Cannot submit proposals to a DENIED direction.
    prop_resp = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "should fail"},
            "input_artifacts": [],
        },
    )
    assert_error(prop_resp, 409, "DIRECTION_NOT_ACTIVE")

    # Cannot approve or archive a DENIED direction.
    approve_denied = admin_client.post(
        f"{API_PREFIX}/directions/{dir_id}/approve",
        json_body={},
    )
    assert_error(approve_denied, 409, "INVALID_TRANSITION")

    archive_denied = admin_client.post(
        f"{API_PREFIX}/directions/{dir_id}/archive",
        json_body={},
    )
    assert_error(archive_denied, 409, "INVALID_TRANSITION")


def test_direction_list_filters_custom_runner_type_and_supersedes(
    admin_client: ApiClient,
    proposer_client: ApiClient,
) -> None:
    """Custom opaque `runner_type`, `supersedes_direction_id`, and list filters work."""
    custom_runner = f"community/verilog-verilator-{unique_id('v')}"
    d1 = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        runner_type=custom_runner,
        title="Verilog Direction v1",
    )
    d2 = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        runner_type=custom_runner,
        title="Verilog Direction v2",
        supersedes_direction_id=d1["direction_id"],
    )
    assert d2["supersedes_direction_id"] == d1["direction_id"]
    assert d2["execution_profile"]["runner_type"] == custom_runner

    # Archive d1 so we have one ARCHIVED and one ACTIVE for the same runner_type.
    arch = admin_client.post(
        f"{API_PREFIX}/directions/{d1['direction_id']}/archive",
        json_body={},
    )
    assert arch.status == 200, arch.text()

    by_runner = proposer_client.get(
        f"{API_PREFIX}/directions",
        params={"runner_type": custom_runner},
        auth=False,
    )
    assert by_runner.status == 200, by_runner.text()
    items = by_runner.json_dict()["items"]
    ids = {item["direction_id"] for item in items}
    assert ids == {d1["direction_id"], d2["direction_id"]}

    active_only = proposer_client.get(
        f"{API_PREFIX}/directions",
        params={"runner_type": custom_runner, "status": "ACTIVE"},
        auth=False,
    )
    assert active_only.status == 200, active_only.text()
    active_ids = {item["direction_id"] for item in active_only.json_dict()["items"]}
    assert active_ids == {d2["direction_id"]}

    archived_only = proposer_client.get(
        f"{API_PREFIX}/directions",
        params={"runner_type": custom_runner, "status": "ARCHIVED"},
        auth=False,
    )
    assert archived_only.status == 200, archived_only.text()
    archived_ids = {item["direction_id"] for item in archived_only.json_dict()["items"]}
    assert archived_ids == {d1["direction_id"]}

    # Unknown direction returns 404 NOT_FOUND.
    missing = proposer_client.get(
        f"{API_PREFIX}/directions/{unique_id('missing')}",
        auth=False,
    )
    assert_error(missing, 404, "NOT_FOUND")


@pytest.mark.parametrize(
    ("bad_mode",),
    [
        ("AUTO_RULE",),
        ("AUTO",),
        ("NONE",),
    ],
)
def test_direction_rejects_non_reviewer_lease_acceptance_mode(
    admin_client: ApiClient,
    bad_mode: str,
) -> None:
    """Acceptance Gate is REVIEWER_LEASE only; server-side AUTO_RULE is forbidden."""
    payload = make_direction_payload(
        acceptance_criteria={"mode": bad_mode, "threshold": 0.9},
    )
    resp = admin_client.post(f"{API_PREFIX}/directions", json_body=payload)
    assert resp.status == 400, f"Expected 400 for mode={bad_mode!r}: {resp.text()}"
    code = resp.error_code()
    assert code in ("SCHEMA_VALIDATION_FAILED", "INVALID_POLICY"), (
        f"Unexpected error code {code!r} for forbidden acceptance mode {bad_mode!r}"
    )


def test_direction_rejects_invalid_indexed_metric_pointer_and_policy(
    admin_client: ApiClient,
) -> None:
    """Invalid RFC 6901 pointers and invalid operational bounds are rejected."""
    bad_ptr_payload = make_direction_payload(
        indexed_metrics={
            "bad_score": {"pointer": "metrics/no_leading_slash", "order": "desc"}
        }
    )
    ptr_resp = admin_client.post(f"{API_PREFIX}/directions", json_body=bad_ptr_payload)
    assert ptr_resp.status == 400, ptr_resp.text()
    assert ptr_resp.error_code() in ("INVALID_POINTER", "SCHEMA_VALIDATION_FAILED")

    bad_ttl_payload = make_direction_payload(
        stage_ttls={"proposal_sec": 0.0, "verified_sec": 60.0, "evidenced_sec": 60.0}
    )
    ttl_resp = admin_client.post(f"{API_PREFIX}/directions", json_body=bad_ttl_payload)
    assert ttl_resp.status == 400, ttl_resp.text()
    assert ttl_resp.error_code() in ("SCHEMA_VALIDATION_FAILED", "INVALID_POLICY")

    bad_parents_payload = make_direction_payload(max_structural_parents=1)
    par_resp = admin_client.post(
        f"{API_PREFIX}/directions", json_body=bad_parents_payload
    )
    assert par_resp.status == 400, par_resp.text()
    assert par_resp.error_code() in ("SCHEMA_VALIDATION_FAILED", "INVALID_POLICY")


@pytest.mark.parametrize(
    ("field", "mutated_value"),
    [
        ("title", "Mutated Title"),
        ("hypothesis_schema", {"type": "object", "required": ["other"]}),
        ("verification_rubric", "completely different rubric"),
        (
            "execution_profile",
            {
                "runner_type": "avgrs.test/tampered-runner",
                "input_slots": [],
                "evidence_schema": {"type": "object"},
                "output_slots": [],
            },
        ),
        ("acceptance_criteria", {"mode": "REVIEWER_LEASE", "extra": True}),
        (
            "indexed_metrics",
            {"other": {"pointer": "/metrics/other", "order": "asc"}},
        ),
        ("supersedes_direction_id", "dir-fake"),
        ("required_evidence_count", 3),
        ("max_structural_parents", 4),
        ("max_void_depth", 5),
        ("allow_self_attestation", True),
    ],
)
def test_direction_semantic_immutability_rejects_patch(
    admin_client: ApiClient,
    active_direction: dict[str, object],
    field: str,
    mutated_value: object,
) -> None:
    """Once ACTIVE, semantic/execution contract fields are strictly immutable."""
    dir_id = active_direction["direction_id"]
    before = admin_client.get(f"{API_PREFIX}/directions/{dir_id}").json_dict()

    resp = admin_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={field: mutated_value},
    )
    assert_error(resp, 400, "IMMUTABLE_FIELD")

    after = admin_client.get(f"{API_PREFIX}/directions/{dir_id}").json_dict()
    assert after[field] == before[field]


def test_direction_patch_config_is_prospective_only_for_ttls_and_leases(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
) -> None:
    """`PATCH /config` updates operational knobs prospectively without shrinking
    existing stage deadlines or existing active lease deadlines."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        stage_ttls={
            "proposal_sec": 600.0,
            "verified_sec": 600.0,
            "evidenced_sec": 600.0,
        },
        max_lease_ttl=300.0,
        max_concurrent_leases=1,
        appeal_cooldown_sec=0.0,
        dispute_ttl=1800.0,
        max_voids_per_node=5,
    )
    dir_id = direction["direction_id"]

    # Create node N1 before config update and claim a lease on it.
    n1 = submit_proposal(proposer_client, dir_id)
    n1_id = n1["node_id"]
    n1_deadline_before = n1["stage_deadline"]
    assert isinstance(n1_deadline_before, (int, float))

    claim1 = auditor_client.post(
        f"{API_PREFIX}/leases/claim",
        json_body={
            "work_kind": "SEMANTIC_AUDIT",
            "direction_ids": [dir_id],
            "worker_id": "auditor-before-patch",
            "requested_ttl_sec": 250.0,
        },
    )
    assert claim1.status == 200, claim1.text()
    lease1 = claim1.json_dict()
    lease1_until_before = lease1["lease_until"]
    assert isinstance(lease1_until_before, (int, float))

    # Prospectively shorten proposal_sec -> 60s and max_lease_ttl -> 30s,
    # and update other operational knobs.
    patch_resp = admin_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={
            "stage_ttls": {
                "proposal_sec": 60.0,
                "verified_sec": 120.0,
                "evidenced_sec": 180.0,
            },
            "appeal_cooldown_sec": 45.0,
            "dispute_ttl": 900.0,
            "max_voids_per_node": 8,
            "max_concurrent_leases": 2,
            "max_lease_ttl": 30.0,
            "description": "Updated operational description",
            "metadata": {"runner_repo": "https://example.org/runner"},
        },
    )
    assert patch_resp.status == 200, patch_resp.text()
    updated = patch_resp.json_dict()
    assert updated["stage_ttls"]["proposal_sec"] == 60.0
    assert updated["appeal_cooldown_sec"] == 45.0
    assert updated["dispute_ttl"] == 900.0
    assert updated["max_voids_per_node"] == 8
    assert updated["max_concurrent_leases"] == 2
    assert updated["max_lease_ttl"] == 30.0
    assert updated["description"] == "Updated operational description"
    assert updated["metadata"] == {"runner_repo": "https://example.org/runner"}

    # Existing node N1 MUST retain its original 600s deadline.
    n1_after_patch = proposer_client.get(f"{API_PREFIX}/nodes/{n1_id}").json_dict()
    assert n1_after_patch["stage_deadline"] == n1_deadline_before

    # Create node N2 AFTER config update; N2 gets the new 60s TTL.
    n2 = submit_proposal(proposer_client, dir_id)
    n2_id = n2["node_id"]
    n2_deadline = n2["stage_deadline"]
    assert isinstance(n2_deadline, (int, float))
    assert n2_deadline < n1_deadline_before

    # Advance clock by 70s:
    # - N2 (60s TTL) MUST now be derived EXPIRED.
    # - N1 (600s TTL) MUST still be PROPOSAL.
    # - lease1 (250s TTL claimed before patch) MUST still be renewable (not expired
    #   by the new 30s max_lease_ttl).
    advance_clock(admin_client, 70.0)

    n2_later = proposer_client.get(f"{API_PREFIX}/nodes/{n2_id}").json_dict()
    assert n2_later["effective_stage"] == "EXPIRED"

    n1_later = proposer_client.get(f"{API_PREFIX}/nodes/{n1_id}").json_dict()
    assert n1_later["effective_stage"] == "PROPOSAL"

    renew1 = auditor_client.post(
        f"{API_PREFIX}/leases/{lease1['lease_id']}/renew",
        json_body={"claim_token": lease1["claim_token"], "extend_sec": 20.0},
    )
    assert renew1.status == 200, (
        f"Existing lease must not be retroactively expired by config patch: "
        f"{renew1.text()}"
    )

    # Create N3 and claim a new lease asking for 200s; must be clamped to new 30s cap.
    _ = submit_proposal(proposer_client, dir_id)
    clock_now = advance_clock(admin_client, 0.0)["now"]
    assert isinstance(clock_now, (int, float))

    claim3 = auditor_client.post(
        f"{API_PREFIX}/leases/claim",
        json_body={
            "work_kind": "SEMANTIC_AUDIT",
            "direction_ids": [dir_id],
            "worker_id": "auditor-after-patch",
            "requested_ttl_sec": 200.0,
        },
    )
    assert claim3.status == 200, claim3.text()
    lease3 = claim3.json_dict()
    assert lease3["lease_until"] <= clock_now + 30.0 + 1e-6


def test_direction_create_idempotency_replay_and_conflict(
    admin_client: ApiClient,
) -> None:
    """POST /directions replays identical Idempotency-Key and rejects conflict."""
    key = idempotency_key("dir-create")
    payload = make_direction_payload(title="Idempotent Direction")

    r1 = admin_client.post(f"{API_PREFIX}/directions", json_body=payload, idem_key=key)
    assert r1.status == 201, r1.text()

    r2 = admin_client.post(f"{API_PREFIX}/directions", json_body=payload, idem_key=key)
    assert r2.status == 201, r2.text()
    assert r2.json_dict()["direction_id"] == r1.json_dict()["direction_id"]

    different_payload = make_direction_payload(title="Conflicting Direction")
    r3 = admin_client.post(
        f"{API_PREFIX}/directions", json_body=different_payload, idem_key=key
    )
    assert_error(r3, 409, "IDEMPOTENCY_CONFLICT")


@pytest.mark.parametrize(
    ("field", "float_val"),
    [
        ("max_void_depth", 3.0),
        ("max_voids_per_node", 5.0),
        ("max_concurrent_leases", 2.0),
        ("required_evidence_count", 1.0),
        ("max_structural_parents", 2.0),
    ],
)
def test_h2_float_integer_policy_fields_rejected_at_registration(
    admin_client: ApiClient,
    field: str,
    float_val: float,
) -> None:
    """H2: JSON float values like 3.0 for integer policy fields MUST be rejected."""
    payload = make_direction_payload(title=f"Float {field} Direction")
    payload[field] = float_val
    resp = admin_client.post(f"{API_PREFIX}/directions", json_body=payload)
    assert resp.status == 400, resp.text()
    assert resp.error_code() in ("SCHEMA_VALIDATION_FAILED", "INVALID_POLICY")


@pytest.mark.parametrize(
    ("field", "float_val"),
    [
        ("max_voids_per_node", 4.0),
        ("max_concurrent_leases", 2.0),
    ],
)
def test_h2_float_integer_fields_rejected_on_config_patch(
    admin_client: ApiClient,
    field: str,
    float_val: float,
) -> None:
    """H2: PATCH /config also rejects JSON floats for integer operational knobs."""
    direction = register_active_direction(admin_client)
    dir_id = str(direction["direction_id"])
    resp = admin_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={field: float_val},
    )
    assert resp.status == 400, resp.text()
    assert resp.error_code() in ("SCHEMA_VALIDATION_FAILED", "INVALID_POLICY")
