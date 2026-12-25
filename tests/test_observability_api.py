"""Focused pytest suite for v0.1.1 Observability, Audit, SSE, and CORS APIs."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from avgrs.protocol.schemas import (
    COMPONENT_SCHEMAS,
    build_openapi_spec,
    load_openapi_spec,
)
from avgrs.server import ServerConfig, create_app
from avgrs.server.__main__ import build_parser, parse_cors_origins
from avgrs.service import (
    Actor,
    ActorRole,
    AuthAction,
    AvgrsService,
    BearerTokenAuthPolicy,
    BroadcasterEventSink,
    EarliestDeadlineLeaseScheduler,
    FrictionRingBuffer,
    GateRegistry,
    InMemoryRateLimiter,
    LocalFsBlobStore,
    NoopEventSink,
    QuorumEvidenceGate,
    ReviewerLeaseAcceptanceGate,
    SingleArbiterDisputeGate,
    SingleAuditorSemanticGate,
    SqliteStateStore,
)
from avgrs.service import TestClock as DeterministicClock

TestClient = pytest.importorskip("fastapi.testclient").TestClient

ADMIN_HEADERS = {"Authorization": "Bearer avgrs-admin-token"}
PROPOSER_HEADERS = {"Authorization": "Bearer avgrs-proposer-token"}
AUDITOR_HEADERS = {"Authorization": "Bearer avgrs-auditor-token"}
EVIDENCER_HEADERS = {"Authorization": "Bearer avgrs-evidencer-1-token"}
REVIEWER_HEADERS = {"Authorization": "Bearer avgrs-reviewer-token"}
DISPUTER_HEADERS = {"Authorization": "Bearer avgrs-disputer-token"}
UNPRIVILEGED_HEADERS = {"Authorization": "Bearer avgrs-unprivileged-token"}


def _validate_schema(schema_name: str, instance: object) -> None:
    validator = Draft202012Validator(
        {
            "components": {"schemas": dict(COMPONENT_SCHEMAS)},
            "$ref": f"#/components/schemas/{schema_name}",
        }
    )
    errors = list(validator.iter_errors(instance))
    assert not errors, f"{schema_name} validation errors: {errors}"


def _direction_payload(
    direction_id: str,
    *,
    title: str = "Test Direction",
    metadata: dict | None = None,
) -> dict:
    payload: dict = {
        "direction_id": direction_id,
        "title": title,
        "description": "Observability test direction",
        "hypothesis_schema": {
            "type": "object",
            "required": ["claim"],
            "properties": {"claim": {"type": "string"}},
        },
        "verification_rubric": "Check structural soundness.",
        "execution_profile": {
            "runner_type": "python-sim",
            "input_slots": [],
            "evidence_schema": {
                "type": "object",
                "required": ["score"],
                "properties": {"score": {"type": "number"}},
            },
            "output_slots": [],
        },
        "acceptance_criteria": {
            "policy_mode": "REVIEWER_LEASE",
            "description": "Score must be positive.",
        },
        "indexed_metrics": {
            "score": {
                "pointer": "/score",
                "order": "desc",
                "aggregation": "median",
            }
        },
        "stage_ttls": {
            "proposal_sec": 600,
            "verified_sec": 600,
            "evidenced_sec": 600,
        },
        "appeal_cooldown_sec": 60,
        "dispute_ttl": 600,
        "max_voids_per_node": 3,
        "max_concurrent_leases": 2,
        "max_lease_ttl": 300,
        "required_evidence_count": 1,
        "allow_self_attestation": False,
    }
    if metadata is not None:
        payload["metadata"] = metadata
    return payload


def _make_app(
    tmp_path: Path,
    *,
    cors_origins: tuple[str, ...] = (),
    max_artifact_bytes: int = 1024 * 1024,
    sse_keepalive_sec: float = 15.0,
    event_sink: object | None = None,
):
    cfg = ServerConfig(
        db_path=str(tmp_path / "state.sqlite3"),
        blob_root=str(tmp_path / "blobs"),
        enable_test_clock=True,
        conformance_tokens=True,
        cors_origins=cors_origins,
        max_artifact_bytes=max_artifact_bytes,
        sse_keepalive_sec=sse_keepalive_sec,
    )
    if event_sink is not None:
        return create_app(config=cfg, event_sink=event_sink)  # type: ignore[arg-type]
    return create_app(config=cfg)


def _create_approved_direction(
    client,
    direction_id: str,
    *,
    headers: dict[str, str] = ADMIN_HEADERS,
    metadata: dict | None = None,
) -> dict:
    resp = client.post(
        "/api/v1/directions",
        json=_direction_payload(direction_id, metadata=metadata),
        headers={**headers, "Idempotency-Key": f"create-{direction_id}"},
    )
    assert resp.status_code == 201, resp.text
    approve = client.post(
        f"/api/v1/directions/{direction_id}/approve",
        json={"reason": "Approved for testing"},
        headers={**ADMIN_HEADERS, "Idempotency-Key": f"approve-{direction_id}"},
    )
    assert approve.status_code == 200, approve.text
    return approve.json()


def _create_node(
    client,
    direction_id: str,
    *,
    claim: str = "Hypothesis A",
    external_refs: list[str] | None = None,
    parents: list[dict] | None = None,
    lineage_kind: str = "NOVEL",
    key: str = "node-1",
) -> dict:
    resp = client.post(
        f"/api/v1/directions/{direction_id}/nodes",
        json={
            "lineage_kind": lineage_kind,
            "parents": parents or [],
            "payload": {"claim": claim},
            "input_artifacts": [],
            "informational_edges": [],
            "external_refs": external_refs or [],
        },
        headers={**PROPOSER_HEADERS, "Idempotency-Key": key},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _advance_node_to_accepted(client, direction_id: str, node_id: str) -> dict:
    # 1. Semantic Audit
    audit_claim = client.post(
        "/api/v1/leases/claim",
        json={
            "worker_id": "auditor-w1",
            "work_kind": "SEMANTIC_AUDIT",
            "direction_ids": [direction_id],
        },
        headers=AUDITOR_HEADERS,
    )
    assert audit_claim.status_code == 200, audit_claim.text
    audit_lease = audit_claim.json()
    assert audit_lease["node_id"] == node_id
    audit_sub = client.post(
        f"/api/v1/leases/{audit_lease['lease_id']}/submit",
        json={
            "claim_token": audit_lease["claim_token"],
            "verdict": "PASS",
            "reason_code": "VALID",
            "rubric_receipt": {"ok": True},
        },
        headers={**AUDITOR_HEADERS, "Idempotency-Key": f"audit-{node_id}"},
    )
    assert audit_sub.status_code == 200, audit_sub.text

    # 2. Evidence Run
    ev_claim = client.post(
        "/api/v1/leases/claim",
        json={
            "worker_id": "evidencer-w1",
            "work_kind": "EVIDENCE_RUN",
            "direction_ids": [direction_id],
        },
        headers=EVIDENCER_HEADERS,
    )
    assert ev_claim.status_code == 200, ev_claim.text
    ev_lease = ev_claim.json()
    ev_sub = client.post(
        f"/api/v1/leases/{ev_lease['lease_id']}/submit",
        json={
            "claim_token": ev_lease["claim_token"],
            "evidence_payload": {"score": 0.91},
            "output_artifacts": [],
            "receipt": {"exit_code": 0},
        },
        headers={**EVIDENCER_HEADERS, "Idempotency-Key": f"ev-{node_id}"},
    )
    assert ev_sub.status_code == 200, ev_sub.text

    # 3. Acceptance Review
    rev_claim = client.post(
        "/api/v1/leases/claim",
        json={
            "worker_id": "reviewer-w1",
            "work_kind": "ACCEPTANCE_REVIEW",
            "direction_ids": [direction_id],
        },
        headers=REVIEWER_HEADERS,
    )
    assert rev_claim.status_code == 200, rev_claim.text
    rev_lease = rev_claim.json()
    rev_sub = client.post(
        f"/api/v1/leases/{rev_lease['lease_id']}/submit",
        json={
            "claim_token": rev_lease["claim_token"],
            "verdict": "PASS",
            "reason_code": "MEETS_RUBRIC",
            "review_receipt": {"approved": True},
        },
        headers={**REVIEWER_HEADERS, "Idempotency-Key": f"rev-{node_id}"},
    )
    assert rev_sub.status_code == 200, rev_sub.text
    return client.get(f"/api/v1/nodes/{node_id}").json()


# ---------------------------------------------------------------------------
# 1. GET /api/v1/me & AuthAction.READ_OBSERVABILITY
# ---------------------------------------------------------------------------


def test_me_and_read_observability_auth(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        # Anonymous requests to all authenticated observability routes return 401
        for path in (
            "/api/v1/me",
            "/api/v1/leases",
            "/api/v1/activity",
            "/api/v1/actors",
            "/api/v1/external-refs",
            "/api/v1/events/stream",
        ):
            anon = client.get(path)
            assert anon.status_code == 401, (
                f"{path} expected 401, got {anon.status_code}"
            )
            assert anon.json()["error"]["code"] == "UNAUTHORIZED"

        # Invalid token also returns 401
        bad = client.get(
            "/api/v1/me", headers={"Authorization": "Bearer totally-bogus-token"}
        )
        assert bad.status_code == 401

        # Untrusted metadata.admin_actor_ids MUST NOT grant admin ownership in /me
        # (keeps GET /api/v1/me strictly aligned with AuthPolicy.authorize).
        _create_approved_direction(
            client,
            "dir-proposer",
            headers=PROPOSER_HEADERS,
            metadata={"admin_actor_ids": ["proposer"]},
        )
        _create_approved_direction(client, "dir-admin", headers=ADMIN_HEADERS)

        # Admin /me
        admin_me = client.get("/api/v1/me", headers=ADMIN_HEADERS)
        assert admin_me.status_code == 200
        admin_data = admin_me.json()
        _validate_schema("MeResponse", admin_data)
        assert admin_data["actor_id"] == "admin"
        assert "SYSTEM_ADMIN" in admin_data["roles"]
        assert admin_data["admin_direction_ids"] == []

        # Non-admin (proposer) /me
        prop_me = client.get("/api/v1/me", headers=PROPOSER_HEADERS)
        assert prop_me.status_code == 200
        prop_data = prop_me.json()
        _validate_schema("MeResponse", prop_data)
        assert prop_data["actor_id"] == "proposer"
        assert "SYSTEM_ADMIN" not in prop_data["roles"]
        assert prop_data["admin_direction_ids"] == []

        # Unprivileged non-admin authenticated user gets 200 across all observability
        # endpoints (AuthAction.READ_OBSERVABILITY requires login, NOT admin role)
        for path in (
            "/api/v1/me",
            "/api/v1/leases",
            "/api/v1/activity",
            "/api/v1/actors",
            "/api/v1/external-refs",
        ):
            ok = client.get(path, headers=UNPRIVILEGED_HEADERS)
            assert ok.status_code == 200, f"{path} failed for unprivileged: {ok.text}"


# ---------------------------------------------------------------------------
# 2. GET /api/v1/leases (filters, statuses, pagination, claim_token redaction)
# ---------------------------------------------------------------------------


def test_leases_filters_statuses_and_never_leaks_claim_token(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _create_approved_direction(client, "dir-leases")
        # Create and accept parent node (produces 3 completed leases)
        parent = _create_node(client, "dir-leases", claim="Parent", key="n-parent")
        parent_accepted = _advance_node_to_accepted(
            client, "dir-leases", parent["node_id"]
        )

        # Create child node pinned to parent; claim SEMANTIC_AUDIT lease -> will be
        # invalidated when parent is rolled back via dispute!
        child = _create_node(
            client,
            "dir-leases",
            claim="Child",
            lineage_kind="EXPLOIT",
            parents=[
                {
                    "parent_node_id": parent_accepted["node_id"],
                    "parent_tx_id": parent_accepted["head_tx_id"],
                }
            ],
            key="n-child",
        )
        child_claim = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "auditor-child",
                "work_kind": "SEMANTIC_AUDIT",
                "direction_ids": ["dir-leases"],
            },
            headers=AUDITOR_HEADERS,
        )
        assert child_claim.status_code == 200
        child_lease = child_claim.json()
        assert child_lease["node_id"] == child["node_id"]
        secret_tokens = [child_lease["claim_token"]]

        # Open & uphold rollback dispute on parent -> invalidates child's active lease
        dispute_resp = client.post(
            f"/api/v1/nodes/{parent_accepted['node_id']}/disputes",
            json={
                "target_tx_id": parent_accepted["head_tx_id"],
                "reason_code": "FLAW",
                "rationale": "Found defect in acceptance",
            },
            headers={**DISPUTER_HEADERS, "Idempotency-Key": "disp-parent"},
        )
        assert dispute_resp.status_code == 201, dispute_resp.text
        arb_claim = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "arbiter-w1",
                "work_kind": "DISPUTE_REVIEW",
                "direction_ids": ["dir-leases"],
            },
            headers=ADMIN_HEADERS,
        )
        assert arb_claim.status_code == 200
        arb_lease = arb_claim.json()
        secret_tokens.append(arb_lease["claim_token"])
        arb_sub = client.post(
            f"/api/v1/leases/{arb_lease['lease_id']}/submit",
            json={
                "claim_token": arb_lease["claim_token"],
                "verdict": "UPHOLD_ROLLBACK",
                "reason_code": "CONFIRMED",
                "adjudication_receipt": {"rollback": True},
            },
            headers={**ADMIN_HEADERS, "Idempotency-Key": "arb-parent"},
        )
        assert arb_sub.status_code == 200, arb_sub.text

        # Create node3, claim lease, then advance clock past lease_until -> expired
        node3 = _create_node(client, "dir-leases", claim="Node 3", key="n-3")
        exp_claim = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "auditor-exp",
                "work_kind": "SEMANTIC_AUDIT",
                "direction_ids": ["dir-leases"],
                "requested_ttl_sec": 30,
            },
            headers=AUDITOR_HEADERS,
        )
        assert exp_claim.status_code == 200
        exp_lease = exp_claim.json()
        assert exp_lease["node_id"] == node3["node_id"]
        secret_tokens.append(exp_lease["claim_token"])

        adv = client.post("/api/v1/_test/clock/advance", json={"seconds": 40})
        assert adv.status_code == 200

        # Claim fresh active lease on node3
        active_claim = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "auditor-active",
                "work_kind": "SEMANTIC_AUDIT",
                "direction_ids": ["dir-leases"],
                "requested_ttl_sec": 120,
            },
            headers=AUDITOR_HEADERS,
        )
        assert active_claim.status_code == 200
        active_lease = active_claim.json()
        secret_tokens.append(active_lease["claim_token"])

        # Fetch all leases as unprivileged authenticated user
        all_resp = client.get("/api/v1/leases", headers=UNPRIVILEGED_HEADERS)
        assert all_resp.status_code == 200
        raw_text = all_resp.text
        assert "claim_token" not in raw_text
        for token in secret_tokens:
            assert token not in raw_text

        data = all_resp.json()
        _validate_schema("LeaseListResponse", data)
        statuses = {item["status"] for item in data["items"]}
        assert statuses == {"active", "completed", "invalidated", "expired"}

        # Check each status filter
        for expected_status, expected_id in (
            ("active", active_lease["lease_id"]),
            ("invalidated", child_lease["lease_id"]),
            ("expired", exp_lease["lease_id"]),
        ):
            filtered = client.get(
                "/api/v1/leases",
                params={"status": expected_status, "direction_id": "dir-leases"},
                headers=UNPRIVILEGED_HEADERS,
            )
            assert filtered.status_code == 200
            _validate_schema("LeaseListResponse", filtered.json())
            ids = {item["lease_id"] for item in filtered.json()["items"]}
            assert expected_id in ids
            assert all(
                item["status"] == expected_status for item in filtered.json()["items"]
            )

        # Filter by work_kind & actor_id
        by_actor = client.get(
            "/api/v1/leases",
            params={"work_kind": "DISPUTE_REVIEW", "actor_id": "admin"},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert by_actor.status_code == 200
        assert [i["lease_id"] for i in by_actor.json()["items"]] == [
            arb_lease["lease_id"]
        ]

        # Cursor pagination
        seen_ids: list[str] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {"limit": 2}
            if cursor is not None:
                params["cursor"] = cursor
            page = client.get(
                "/api/v1/leases", params=params, headers=UNPRIVILEGED_HEADERS
            )
            assert page.status_code == 200
            payload = page.json()
            _validate_schema("LeaseListResponse", payload)
            seen_ids.extend(item["lease_id"] for item in payload["items"])
            cursor = payload["next_cursor"]
            if cursor is None:
                break
        assert len(seen_ids) == len(set(seen_ids)) == len(data["items"])


# ---------------------------------------------------------------------------
# 3. GET /api/v1/external-refs (list mode authenticated vs ?uri= public)
# ---------------------------------------------------------------------------


def test_external_refs_directory_and_public_lookup(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        _create_approved_direction(client, "dir-a")
        _create_approved_direction(client, "dir-b")
        _create_node(
            client,
            "dir-a",
            claim="Paper 1",
            external_refs=[
                "https://arxiv.org/abs/1612.00796",
                "https://doi.org/10.1000/test-doi",
            ],
            key="ext-1",
        )
        _create_node(
            client,
            "dir-b",
            claim="Paper 2",
            external_refs=["arXiv:1612.00796"],
            key="ext-2",
        )

        # Public ?uri=... lookup works WITHOUT Authorization header
        pub = client.get("/api/v1/external-refs", params={"uri": "arxiv:1612.00796"})
        assert pub.status_code == 200, pub.text
        pub_data = pub.json()
        _validate_schema("ExternalRefLookupResponse", pub_data)
        assert pub_data["canonical_uri"] == "arxiv:1612.00796"
        assert len(pub_data["items"]) == 2

        # List mode without auth -> 401
        assert client.get("/api/v1/external-refs").status_code == 401

        # List mode authenticated (non-admin)
        listing = client.get("/api/v1/external-refs", headers=UNPRIVILEGED_HEADERS)
        assert listing.status_code == 200, listing.text
        list_data = listing.json()
        _validate_schema("ExternalRefListResponse", list_data)
        by_uri = {item["canonical_uri"]: item for item in list_data["items"]}
        assert by_uri["arxiv:1612.00796"]["node_count"] == 2
        assert sorted(by_uri["arxiv:1612.00796"]["direction_ids"]) == ["dir-a", "dir-b"]
        assert by_uri["doi:10.1000/test-doi"]["node_count"] == 1
        assert by_uri["doi:10.1000/test-doi"]["direction_ids"] == ["dir-a"]

        # Filter by direction_id & substring q
        only_b = client.get(
            "/api/v1/external-refs",
            params={"direction_id": "dir-b"},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert only_b.status_code == 200
        assert [i["canonical_uri"] for i in only_b.json()["items"]] == [
            "arxiv:1612.00796"
        ]

        search_doi = client.get(
            "/api/v1/external-refs",
            params={"q": "TEST-DOI"},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert search_doi.status_code == 200
        assert [i["canonical_uri"] for i in search_doi.json()["items"]] == [
            "doi:10.1000/test-doi"
        ]

        # Pagination with limit=1
        p1 = client.get(
            "/api/v1/external-refs",
            params={"limit": 1},
            headers=UNPRIVILEGED_HEADERS,
        ).json()
        assert len(p1["items"]) == 1 and p1["next_cursor"] is not None
        p2 = client.get(
            "/api/v1/external-refs",
            params={"limit": 1, "cursor": p1["next_cursor"]},
            headers=UNPRIVILEGED_HEADERS,
        ).json()
        assert len(p2["items"]) == 1
        assert p1["items"][0]["canonical_uri"] != p2["items"][0]["canonical_uri"]


# ---------------------------------------------------------------------------
# 4. direction_events audit persistence (create/approve/deny/archive/config diff)
# ---------------------------------------------------------------------------


def test_direction_events_audit_persistence_and_config_diff(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        # Direction 1: CREATED -> APPROVED -> CONFIG_UPDATED -> ARCHIVED
        _create_approved_direction(client, "dir-life")
        patch = client.patch(
            "/api/v1/directions/dir-life/config",
            json={
                "max_concurrent_leases": 5,
                "appeal_cooldown_sec": 120,
                "description": "Updated description",
            },
            headers=ADMIN_HEADERS,
        )
        assert patch.status_code == 200, patch.text

        archive = client.post(
            "/api/v1/directions/dir-life/archive",
            json={"reason": "Experiment completed"},
            headers={**ADMIN_HEADERS, "Idempotency-Key": "arch-life"},
        )
        assert archive.status_code == 200, archive.text

        # Direction 2: CREATED -> DENIED
        create_deny = client.post(
            "/api/v1/directions",
            json=_direction_payload("dir-deny"),
            headers={**PROPOSER_HEADERS, "Idempotency-Key": "create-deny"},
        )
        assert create_deny.status_code == 201
        deny = client.post(
            "/api/v1/directions/dir-deny/deny",
            json={"reason": "Out of scope"},
            headers={**ADMIN_HEADERS, "Idempotency-Key": "deny-dir"},
        )
        assert deny.status_code == 200

        # Verify direction_events directly in SQLite & via GET /api/v1/activity
        life_events = app.state.service._state_store.list_direction_events("dir-life")
        assert [e.kind.value for e in life_events] == [
            "CREATED",
            "APPROVED",
            "CONFIG_UPDATED",
            "ARCHIVED",
        ]
        cfg_evt = life_events[2]
        assert set(cfg_evt.data["changed_fields"]) == {
            "max_concurrent_leases",
            "appeal_cooldown_sec",
            "description",
        }
        assert cfg_evt.data["diff"]["max_concurrent_leases"] == {
            "before": 2,
            "after": 5,
        }
        assert cfg_evt.data["diff"]["appeal_cooldown_sec"] == {
            "before": 60.0,
            "after": 120.0,
        }
        assert life_events[1].data["reason"] == "Approved for testing"
        assert life_events[3].data["reason"] == "Experiment completed"

        deny_events = app.state.service._state_store.list_direction_events("dir-deny")
        assert [e.kind.value for e in deny_events] == ["CREATED", "DENIED"]
        assert deny_events[1].data["reason"] == "Out of scope"

        # Check via GET /api/v1/activity?kinds=direction_event&order=asc
        act = client.get(
            "/api/v1/activity",
            params={
                "direction_id": "dir-life",
                "kinds": "direction_event",
                "order": "asc",
            },
            headers=UNPRIVILEGED_HEADERS,
        )
        assert act.status_code == 200
        act_data = act.json()
        _validate_schema("ActivityListResponse", act_data)
        assert [item["details"]["event_kind"] for item in act_data["items"]] == [
            "CREATED",
            "APPROVED",
            "CONFIG_UPDATED",
            "ARCHIVED",
        ]


# ---------------------------------------------------------------------------
# 5. Friction ring buffer (400/403/409/413/429 + RELEASE, NEVER 401/tokens)
# ---------------------------------------------------------------------------


def test_friction_ring_buffer_errors_release_and_no_401_leak(tmp_path: Path) -> None:
    app = _make_app(tmp_path, max_artifact_bytes=16)
    with TestClient(app) as client:
        _create_approved_direction(client, "dir-fric")
        node = _create_node(client, "dir-fric", claim="Fric node", key="n-fric")

        # 401 probe with distinctive token -> MUST NEVER be recorded or leaked
        secret_probe = "secret-bearer-probe-token-999"
        r401 = client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {secret_probe}"},
        )
        assert r401.status_code == 401

        # 404 -> NOT recorded in friction buffer
        r404 = client.get("/api/v1/nodes/does-not-exist")
        assert r404.status_code == 404

        # 400 -> recorded
        r400 = client.post(
            "/api/v1/directions",
            content=b"{not-json",
            headers={**PROPOSER_HEADERS, "Content-Type": "application/json"},
        )
        assert r400.status_code == 400

        # 403 -> recorded (unprivileged trying to claim DISPUTE_REVIEW)
        r403 = client.post(
            "/api/v1/leases/claim",
            json={"worker_id": "w", "work_kind": "DISPUTE_REVIEW"},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert r403.status_code == 403

        # 409 -> recorded (duplicate direction_id)
        r409 = client.post(
            "/api/v1/directions",
            json=_direction_payload("dir-fric"),
            headers={**ADMIN_HEADERS, "Idempotency-Key": "dup-dir-fric"},
        )
        assert r409.status_code == 409

        # 413 -> recorded (artifact larger than max_artifact_bytes=16)
        r413 = client.post(
            "/api/v1/artifacts",
            content=b"0123456789abcdef-too-large",
            headers={**PROPOSER_HEADERS, "Content-Type": "application/octet-stream"},
        )
        assert r413.status_code == 413

        # Lease RELEASE -> recorded as lease_released with retry_after_sec
        claim = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "auditor-rel",
                "work_kind": "SEMANTIC_AUDIT",
                "direction_ids": ["dir-fric"],
            },
            headers=AUDITOR_HEADERS,
        )
        assert claim.status_code == 200
        lease = claim.json()
        assert lease["node_id"] == node["node_id"]
        rel = client.post(
            f"/api/v1/leases/{lease['lease_id']}/release",
            json={
                "claim_token": lease["claim_token"],
                "reason": "GPU OOM on worker host",
                "retry_after_sec": 15.0,
            },
            headers=AUDITOR_HEADERS,
        )
        assert rel.status_code == 200

        # Check friction entries via GET /api/v1/activity?kinds=friction
        resp = client.get(
            "/api/v1/activity",
            params={"kinds": "friction"},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert resp.status_code == 200
        assert secret_probe not in resp.text
        assert lease["claim_token"] not in resp.text
        items = resp.json()["items"]
        _validate_schema("ActivityListResponse", resp.json())

        statuses = {item["details"]["status_code"] for item in items}
        assert {400, 403, 409, 413}.issubset(statuses)
        assert 401 not in statuses
        assert 404 not in statuses

        released = [
            item for item in items if item["details"]["kind"] == "lease_released"
        ]
        assert len(released) == 1
        assert released[0]["lease_id"] == lease["lease_id"]
        assert released[0]["details"]["retry_after_sec"] == 0.0
        assert "GPU OOM" in released[0]["details"]["message"]


def test_friction_records_429_rate_limited(tmp_path: Path) -> None:
    store = SqliteStateStore(str(tmp_path / "rl.sqlite3"))
    clock = DeterministicClock(state_store=store)
    limiter = InMemoryRateLimiter(capacity=1, refill_per_sec=0.01)
    policy = BearerTokenAuthPolicy(
        tokens={"rl-tok": Actor("rl-actor", frozenset({ActorRole.CONTRIBUTOR}))},
        rate_limiter=limiter,
    )
    service = AvgrsService(
        state_store=store,
        blob_store=LocalFsBlobStore(str(tmp_path / "blobs"), clock=clock),
        auth_policy=policy,
        gates=GateRegistry(
            SingleAuditorSemanticGate(),
            QuorumEvidenceGate(),
            ReviewerLeaseAcceptanceGate(),
            SingleArbiterDisputeGate(),
        ),
        clock=clock,
        lease_scheduler=EarliestDeadlineLeaseScheduler(),
        event_sink=BroadcasterEventSink(),
        friction_buffer=FrictionRingBuffer(),
        enable_test_clock=True,
    )
    app = create_app(service=service, enable_test_clock=True)
    headers = {"Authorization": "Bearer rl-tok"}
    with TestClient(app) as client:
        # First call consumes the single token for READ_OBSERVABILITY
        assert client.get("/api/v1/me", headers=headers).status_code == 200
        # Second call hits 429 RATE_LIMITED
        r429 = client.get("/api/v1/me", headers=headers)
        assert r429.status_code == 429
        assert r429.json()["error"]["code"] == "RATE_LIMITED"

    entries = service.friction_buffer.snapshot()
    assert len(entries) == 1
    assert entries[0].status_code == 429
    assert entries[0].error_code == "RATE_LIMITED"
    assert entries[0].actor_id == "rl-actor"


# ---------------------------------------------------------------------------
# 6. GET /api/v1/activity (all 6 kinds, filters, asc/desc, cursor pagination)
#    & GET /api/v1/actors
# ---------------------------------------------------------------------------


def test_activity_all_six_kinds_filters_ordering_pagination_and_actors(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        t0 = client.get("/api/v1/_test/clock").json()["now"]
        _create_approved_direction(client, "dir-act")
        client.post("/api/v1/_test/clock/advance", json={"seconds": 5})

        node = _create_node(client, "dir-act", claim="Activity node", key="n-act")
        client.post("/api/v1/_test/clock/advance", json={"seconds": 5})

        accepted = _advance_node_to_accepted(client, "dir-act", node["node_id"])
        t_mid = client.get("/api/v1/_test/clock").json()["now"]
        client.post("/api/v1/_test/clock/advance", json={"seconds": 5})

        # Open a dispute (adds `dispute` kind)
        disp = client.post(
            f"/api/v1/nodes/{accepted['node_id']}/disputes",
            json={
                "target_tx_id": accepted["head_tx_id"],
                "reason_code": "CHECK",
                "rationale": "Audit check",
            },
            headers={**DISPUTER_HEADERS, "Idempotency-Key": "disp-act"},
        )
        assert disp.status_code == 201

        # Trigger a 403 friction event scoped to dir-act (adds `friction` kind)
        r403 = client.post(
            "/api/v1/directions/dir-act/archive",
            json={"reason": "Unauthorized"},
            headers={**PROPOSER_HEADERS, "Idempotency-Key": "forbid-act"},
        )
        assert r403.status_code == 403

        # Fetch all activity (desc default)
        desc_resp = client.get(
            "/api/v1/activity",
            params={"direction_id": "dir-act", "limit": 200},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert desc_resp.status_code == 200
        desc_data = desc_resp.json()
        _validate_schema("ActivityListResponse", desc_data)
        kinds_present = {item["kind"] for item in desc_data["items"]}
        assert kinds_present == {
            "node_event",
            "attestation",
            "dispute",
            "lease",
            "direction_event",
            "friction",
        }
        desc_ts = [item["timestamp"] for item in desc_data["items"]]
        assert desc_ts == sorted(desc_ts, reverse=True)

        # Asc ordering
        asc_resp = client.get(
            "/api/v1/activity",
            params={"direction_id": "dir-act", "order": "asc", "limit": 200},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert asc_resp.status_code == 200
        asc_ts = [item["timestamp"] for item in asc_resp.json()["items"]]
        assert asc_ts == sorted(asc_ts)

        # Multi-kind filter + since filter + actor_id filter
        filtered = client.get(
            "/api/v1/activity",
            params={
                "direction_id": "dir-act",
                "kinds": "dispute,friction",
                "since": t_mid,
            },
            headers=UNPRIVILEGED_HEADERS,
        )
        assert filtered.status_code == 200
        f_items = filtered.json()["items"]
        assert {item["kind"] for item in f_items} == {"dispute", "friction"}
        assert all(item["timestamp"] >= t_mid for item in f_items)

        by_proposer = client.get(
            "/api/v1/activity",
            params={"actor_id": "proposer", "since": t0},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert by_proposer.status_code == 200
        assert by_proposer.json()["items"]
        assert all(
            item["actor_id"] == "proposer" for item in by_proposer.json()["items"]
        )

        # Invalid kinds / non-finite since -> 400
        assert (
            client.get(
                "/api/v1/activity",
                params={"kinds": "bogus_kind"},
                headers=UNPRIVILEGED_HEADERS,
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/api/v1/activity",
                params={"since": "nan"},
                headers=UNPRIVILEGED_HEADERS,
            ).status_code
            == 400
        )

        # Cursor pagination across entire activity feed (limit=3)
        paginated_ids: list[str] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {
                "direction_id": "dir-act",
                "limit": 3,
                "order": "desc",
            }
            if cursor is not None:
                params["cursor"] = cursor
            page = client.get(
                "/api/v1/activity", params=params, headers=UNPRIVILEGED_HEADERS
            )
            assert page.status_code == 200
            payload = page.json()
            _validate_schema("ActivityListResponse", payload)
            paginated_ids.extend(item["id"] for item in payload["items"])
            cursor = payload["next_cursor"]
            if cursor is None:
                break
        assert paginated_ids == [item["id"] for item in desc_data["items"]]

        # GET /api/v1/actors
        actors_resp = client.get(
            "/api/v1/actors",
            params={"direction_id": "dir-act"},
            headers=UNPRIVILEGED_HEADERS,
        )
        assert actors_resp.status_code == 200
        actors_data = actors_resp.json()
        _validate_schema("ActorListResponse", actors_data)
        by_id = {a["actor_id"]: a for a in actors_data["items"]}
        expected_actors = {
            "admin",
            "proposer",
            "auditor",
            "evidencer-1",
            "reviewer",
            "disputer",
        }
        assert expected_actors <= set(by_id)
        assert by_id["evidencer-1"]["attestation_count"] >= 1
        assert by_id["disputer"]["dispute_count"] >= 1
        assert by_id["proposer"]["friction_count"] >= 1
        assert by_id["auditor"]["lease_count"] >= 1


# ---------------------------------------------------------------------------
# 7. GET /api/v1/events/stream (SSE live domain + friction + 401 + disconnect)
# ---------------------------------------------------------------------------


def _read_next_sse_event(lines) -> tuple[str, dict]:
    event_name: str | None = None
    data_lines: list[str] = []
    for raw in lines:
        if raw.startswith(":"):
            continue
        if raw.startswith("event:"):
            event_name = raw.partition(":")[2].strip()
        elif raw.startswith("data:"):
            data_lines.append(raw.partition(":")[2].strip())
        elif raw == "" and event_name is not None:
            return event_name, json.loads("\n".join(data_lines))
    raise AssertionError("SSE stream closed before expected event arrived")


def test_events_stream_sse_live_delivery_auth_and_disconnect(tmp_path: Path) -> None:
    app = _make_app(tmp_path, sse_keepalive_sec=0.2)
    sink = app.state.service.event_sink
    assert isinstance(sink, BroadcasterEventSink)

    with TestClient(app) as client:
        # Anonymous -> 401 JSON envelope
        anon = client.get("/api/v1/events/stream")
        assert anon.status_code == 401
        assert anon.json()["error"]["code"] == "UNAUTHORIZED"

        # Authenticated non-admin SSE stream
        with client.stream(
            "GET", "/api/v1/events/stream", headers=UNPRIVILEGED_HEADERS
        ) as stream:
            assert stream.status_code == 200
            assert stream.headers["content-type"].startswith("text/event-stream")
            assert stream.headers["cache-control"] == "no-cache"

            lines = stream.iter_lines()
            # Initial keepalive comment confirms subscription is active
            first_line = next(lines)
            assert first_line == ": keepalive"
            assert sink.subscriber_count == 1

            # Trigger a 401 probe (must NOT emit friction)
            probe_secret = "sse-secret-probe-token-777"
            assert (
                client.get(
                    "/api/v1/me",
                    headers={"Authorization": f"Bearer {probe_secret}"},
                ).status_code
                == 401
            )

            # Trigger a domain mutation -> emits `event: domain`
            created = client.post(
                "/api/v1/directions",
                json=_direction_payload("dir-sse"),
                headers={**ADMIN_HEADERS, "Idempotency-Key": "create-dir-sse"},
            )
            assert created.status_code == 201

            # Trigger a 400 friction error -> emits `event: friction`
            bad_req = client.post(
                "/api/v1/directions",
                json={"title": "incomplete"},
                headers={**PROPOSER_HEADERS, "Idempotency-Key": "bad-dir-sse"},
            )
            assert bad_req.status_code == 400

            evt1_name, evt1_data = _read_next_sse_event(lines)
            evt2_name, evt2_data = _read_next_sse_event(lines)

            received = {evt1_name: evt1_data, evt2_name: evt2_data}
            assert set(received) == {"domain", "friction"}
            _validate_schema("DomainNotification", received["domain"])
            _validate_schema("FrictionEvent", received["friction"])
            assert received["domain"]["event_type"] == "create_direction"
            assert received["domain"]["direction_id"] == "dir-sse"
            assert received["friction"]["status_code"] == 400
            assert received["friction"]["actor_id"] == "proposer"
            assert probe_secret not in json.dumps(received)

        # Clean disconnect unregisters subscriber
        deadline = time.monotonic() + 2.0
        while sink.subscriber_count > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sink.subscriber_count == 0


def test_create_app_allows_custom_event_sink_override(tmp_path: Path) -> None:
    custom = NoopEventSink()
    app = _make_app(tmp_path, event_sink=custom)
    assert app.state.service.event_sink is custom

    default_app = _make_app(tmp_path / "default")
    assert isinstance(default_app.state.service.event_sink, BroadcasterEventSink)


# ---------------------------------------------------------------------------
# 8. CORS opt-in (`ServerConfig.cors_origins` & `--cors-origins` CLI flag)
# ---------------------------------------------------------------------------


def test_cors_cli_parsing_and_middleware(tmp_path: Path) -> None:
    # CLI parsing: comma-separated, repeatable, deduplicated
    parser = build_parser()
    args = parser.parse_args(
        [
            "--cors-origins",
            "http://localhost:5173, http://127.0.0.1:5173",
            "--cors-origins",
            "http://localhost:5173",
            "--cors-origins",
            "http://localhost:4173",
        ]
    )
    assert parse_cors_origins(args.cors_origins) == (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
    )
    assert parse_cors_origins([]) == ()

    # Default app (no cors_origins) does not emit CORS headers
    no_cors_app = _make_app(tmp_path / "nocors")
    with TestClient(no_cors_app) as client:
        res = client.get("/api/v1/health", headers={"Origin": "http://localhost:5173"})
        assert res.status_code == 200
        assert "access-control-allow-origin" not in res.headers

    # CORS-enabled app responds to preflight & exposes ETag + Content-Length
    cors_app = _make_app(
        tmp_path / "cors",
        cors_origins=("http://localhost:5173", "http://127.0.0.1:5173"),
    )
    with TestClient(cors_app) as client:
        preflight = client.options(
            "/api/v1/artifacts",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "Authorization, Content-Type, Idempotency-Key, X-Expected-Sha256"
                ),
            },
        )
        assert preflight.status_code == 200
        assert (
            preflight.headers.get("access-control-allow-origin")
            == "http://localhost:5173"
        )
        raw_allow_headers = preflight.headers.get("access-control-allow-headers", "")
        allowed_headers = {
            h.strip().lower() for h in raw_allow_headers.split(",") if h.strip()
        }
        assert {
            "authorization",
            "content-type",
            "idempotency-key",
            "x-expected-sha256",
        }.issubset(allowed_headers)

        # Disallowed origin gets no allow-origin header
        denied = client.get("/api/v1/health", headers={"Origin": "http://evil.example"})
        assert denied.status_code == 200
        assert "access-control-allow-origin" not in denied.headers

        # Artifact download exposes ETag and Content-Length
        up = client.post(
            "/api/v1/artifacts",
            content=b"hello cors",
            headers={
                **PROPOSER_HEADERS,
                "Content-Type": "text/plain",
                "Origin": "http://localhost:5173",
            },
        )
        assert up.status_code == 201
        sha = up.json()["sha256"]
        dl = client.get(
            f"/api/v1/artifacts/{sha}",
            headers={"Origin": "http://localhost:5173"},
        )
        assert dl.status_code == 200
        assert dl.headers.get("access-control-allow-origin") == "http://localhost:5173"
        exposed = {
            h.strip().lower()
            for h in dl.headers.get("access-control-expose-headers", "").split(",")
        }
        assert {"etag", "content-length"}.issubset(exposed)


def test_auth_action_read_observability_enum_exists() -> None:
    assert AuthAction.READ_OBSERVABILITY == "READ_OBSERVABILITY"


def test_mcp_skips_sse_and_exposes_observability_tools(tmp_path: Path) -> None:
    pytest.importorskip("mcp.server")
    cfg = ServerConfig(
        db_path=str(tmp_path / "mcp.sqlite3"),
        blob_root=str(tmp_path / "blobs"),
        conformance_tokens=True,
        enable_mcp=True,
    )
    app = create_app(config=cfg)
    with TestClient(app, base_url="http://localhost:8000") as client:
        resp = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert resp.status_code == 200
        names = {t["name"] for t in resp.json()["result"]["tools"]}
        assert {"getMe", "listLeases", "listActivity", "listActors"} <= names
        assert "streamEvents" not in names


# ---------------------------------------------------------------------------
# 9. Phase 1 v0.2+ Observability & Admin Governance REST API Extensions
# ---------------------------------------------------------------------------


def _make_v02_app(
    tmp_path: Path,
    *,
    admin_token: str = "v02-admin-secret",
    reputation_config=None,
    scheduler_config=None,
):
    from avgrs.service import AssignmentSchedulerConfig, ReputationConfig

    cfg = ServerConfig(
        db_path=str(tmp_path / "v02.sqlite3"),
        blob_root=str(tmp_path / "blobs"),
        enable_test_clock=True,
        use_sqlite_auth=True,
        bootstrap_admin_token=admin_token,
        reputation_config=reputation_config or ReputationConfig(),
        scheduler_config=scheduler_config or AssignmentSchedulerConfig(),
        assignment_secret=b"phase1-test-assignment-secret-32b",
    )
    return create_app(config=cfg)


def _invite_and_accept(
    client,
    admin_headers: dict[str, str],
    *,
    label: str,
    username: str,
    roles: list[str] | None = None,
    expires_in_sec: float = 3600.0,
) -> tuple[str, dict[str, str], str]:
    inv = client.post(
        "/api/v1/admin/invites",
        json={
            "label": label,
            "roles": roles
            or ["CONTRIBUTOR", "AUDITOR", "EVIDENCER", "REVIEWER", "DISPUTE_ARBITER"],
            "expires_in_sec": expires_in_sec,
        },
        headers=admin_headers,
    )
    assert inv.status_code == 201, inv.text
    code = inv.json()["invite_code"]
    acc = client.post(
        "/api/v1/invites/accept",
        json={"invite_code": code, "username": username},
    )
    assert acc.status_code == 201, acc.text
    data = acc.json()
    return data["actor_id"], {"Authorization": f"Bearer {data['token']}"}, code


def test_openapi_spec_matches_frozen_json() -> None:
    assert build_openapi_spec() == load_openapi_spec()


def test_me_reputation_extended_summary_and_zero_oracle_leakage(tmp_path: Path) -> None:
    from avgrs.core.types import GateType
    from avgrs.service import ReputationConfig

    rep_cfg = ReputationConfig(
        initial_rep=20.0,
        epoch_gain_cap=10.0,
        dispute_bond_rep=4.0,
        dismissal_threshold=1,
        dismissal_cooldown_sec=0.0,
        dispute_cooldown_sec=0.0,
        rollback_slash_cooldown_sec=120.0,
    )
    app = _make_v02_app(tmp_path, reputation_config=rep_cfg)
    admin_h = {"Authorization": "Bearer v02-admin-secret"}
    with TestClient(app) as client:
        alice_id, alice_h, _ = _invite_and_accept(
            client, admin_h, label="alice", username="alice"
        )
        bob_id, bob_h, _ = _invite_and_accept(
            client, admin_h, label="bob", username="bob"
        )
        assert alice_id == "alice" and bob_id == "bob"

        # Baseline self-reputation summary
        base = client.get("/api/v1/me/reputation", headers=alice_h)
        assert base.status_code == 200, base.text
        base_data = base.json()
        _validate_schema("ReputationResponse", base_data)
        assert base_data == {
            "sponsor_actor_id": "alice",
            "rep": 20.0,
            "available_rep": 20.0,
            "locked_rep": 0.0,
            "epoch_gain": 0.0,
            "epoch_gain_cap": 10.0,
            "cooldown_until": None,
        }

        # Create blinded direction with a canary + open dispute bond + cooldown + gain
        d_payload = _direction_payload("dir-rep-me")
        d_payload["blind_review_leases"] = True
        d_payload["appeal_cooldown_sec"] = 10
        assert (
            client.post(
                "/api/v1/directions",
                json=d_payload,
                headers={**admin_h, "Idempotency-Key": "d-rep-me"},
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/directions/dir-rep-me/approve",
                json={},
                headers={**admin_h, "Idempotency-Key": "a-rep-me"},
            ).status_code
            == 200
        )

        # Register canary (must NEVER leak in /me/reputation)
        canary_resp = client.post(
            "/api/v1/_test/canaries",
            json={
                "direction_id": "dir-rep-me",
                "payload": {"claim": "secret-canary-claim-xyz"},
                "expected_verdict": "FAIL",
            },
        )
        assert canary_resp.status_code == 201, canary_resp.text
        canary_id = canary_resp.json()["canary_id"]

        # Create a node by bob and advance it to VERIFIED so alice can open disputes
        node = client.post(
            "/api/v1/directions/dir-rep-me/nodes",
            json={
                "lineage_kind": "NOVEL",
                "parents": [],
                "payload": {"claim": "blinded-node-secret"},
            },
            headers={**bob_h, "Idempotency-Key": "n-rep-me"},
        ).json()
        nid = node["node_id"]

        # Seed store state for: epoch_gain, cooldown_until, pending credit, dispute bond
        store = app.state.service._state_store
        now = app.state.service._clock.now()
        with store.transaction():
            # Record one prior dismissal so next dispute locks dispute_bond_rep
            store._db.execute(
                "INSERT INTO dispute_policy"
                "(id,sponsor,node,target,bond,decision,resolved) "
                "VALUES(?,?,?,?,?,?,?)",
                ("prior-disp", "alice", nid, "tx-old", 0.0, "GOOD_FAITH", now - 5.0),
            )
            # Record an open dispute with locked bond=4.0
            from avgrs.protocol.schemas import DisputeStatus
            from avgrs.service.adapters import DisputeRecord

            store._save_dispute(
                DisputeRecord(
                    dispute_id="open-disp",
                    direction_id="dir-rep-me",
                    node_id=nid,
                    target_tx_id="tx-open",
                    opened_by="alice",
                    opened_at=now,
                    expires_at=now + 600.0,
                    status=DisputeStatus.OPEN,
                    reason_code="TEST",
                    rationale="Lock bond",
                    evidence_artifacts=(),
                )
            )
            store._db.execute(
                "INSERT INTO dispute_policy(id,sponsor,node,target,bond) "
                "VALUES(?,?,?,?,?)",
                ("open-disp", "alice", nid, "tx-open", 4.0),
            )
            # Reserve epoch gain and set active cooldown + pending credit
            store._reserve_gain("alice", 3.5, now)
            store._db.execute(
                "UPDATE actor_reputation SET cooldown_until=? WHERE sponsor_actor_id=?",
                (now + 120.0, "alice"),
            )
            store._append_rep_event(
                sponsor_actor_id="alice",
                rule="TX_ACTIVE",
                reason="SEMANTIC",
                created_at=now,
                node_id=nid,
                tx_id="blinded-tx-secret",
                gate=GateType.SEMANTIC,
                credit_delta=3.5,
                slash_amount=0.0,
                settle_at=now + 3600.0,
            )

        summary_resp = client.get("/api/v1/me/reputation", headers=alice_h)
        assert summary_resp.status_code == 200, summary_resp.text
        summary = summary_resp.json()
        _validate_schema("ReputationResponse", summary)
        assert summary["rep"] == 20.0
        assert summary["locked_rep"] == 4.0
        assert summary["available_rep"] == 16.0
        assert summary["epoch_gain"] == 3.5
        assert summary["epoch_gain_cap"] == 10.0
        assert summary["cooldown_until"] == pytest.approx(now + 120.0)

        # Zero oracle leakage: no pending counts, canary counts, or blinded IDs
        raw = summary_resp.text
        assert set(summary.keys()) == {
            "sponsor_actor_id",
            "rep",
            "available_rep",
            "locked_rep",
            "epoch_gain",
            "epoch_gain_cap",
            "cooldown_until",
        }
        for forbidden in (canary_id, nid, "blinded-tx-secret", "pending", "canary"):
            assert forbidden not in raw

        # Advance past cooldown -> cooldown_until becomes None
        client.post("/api/v1/_test/clock/advance", json={"seconds": 130.0})
        after_cd = client.get("/api/v1/me/reputation", headers=alice_h).json()
        assert after_cd["cooldown_until"] is None


def test_list_all_repins_filtering_pagination_and_blinding_isolation(
    tmp_path: Path,
) -> None:
    from avgrs.protocol.schemas import RepinStatus
    from avgrs.service.adapters import RepinRequest

    app = _make_v02_app(tmp_path)
    admin_h = {"Authorization": "Bearer v02-admin-secret"}
    with TestClient(app) as client:
        _, alice_h, _ = _invite_and_accept(
            client, admin_h, label="alice", username="alice"
        )
        _, bob_h, _ = _invite_and_accept(client, admin_h, label="bob", username="bob")

        # Create public direction and blinded direction
        pub_d = _direction_payload("dir-pub-repin")
        pub_d["appeal_cooldown_sec"] = 10
        blind_d = _direction_payload("dir-blind-repin")
        blind_d["appeal_cooldown_sec"] = 10
        blind_d["blind_review_leases"] = True
        for did, body in (("dir-pub-repin", pub_d), ("dir-blind-repin", blind_d)):
            assert (
                client.post(
                    "/api/v1/directions",
                    json=body,
                    headers={**admin_h, "Idempotency-Key": f"c-{did}"},
                ).status_code
                == 201
            )
            assert (
                client.post(
                    f"/api/v1/directions/{did}/approve",
                    json={},
                    headers={**admin_h, "Idempotency-Key": f"a-{did}"},
                ).status_code
                == 200
            )

        # Create nodes in both directions
        pub_parent = client.post(
            "/api/v1/directions/dir-pub-repin/nodes",
            json={"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": "p"}},
            headers={**alice_h, "Idempotency-Key": "p-pub"},
        ).json()
        pub_child = client.post(
            "/api/v1/directions/dir-pub-repin/nodes",
            json={"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": "c"}},
            headers={**alice_h, "Idempotency-Key": "c-pub"},
        ).json()
        blind_parent = client.post(
            "/api/v1/directions/dir-blind-repin/nodes",
            json={"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": "bp"}},
            headers={**alice_h, "Idempotency-Key": "p-blind"},
        ).json()
        blind_child = client.post(
            "/api/v1/directions/dir-blind-repin/nodes",
            json={"lineage_kind": "NOVEL", "parents": [], "payload": {"claim": "bc"}},
            headers={**alice_h, "Idempotency-Key": "c-blind"},
        ).json()

        store = app.state.service._state_store
        now = app.state.service._clock.now()
        with store.transaction():
            store._save_repin(
                RepinRequest(
                    repin_id="repin-open",
                    direction_id="dir-pub-repin",
                    node_id=pub_child["node_id"],
                    parent_node_id=pub_parent["node_id"],
                    old_parent_tx_id="tx-old-1",
                    new_parent_tx_id="tx-new-1",
                    child_head_tx_id=pub_child["head_tx_id"],
                    requested_by="alice",
                    rationale="Open public repin",
                    created_at=now,
                    expires_at=now + 600.0,
                    status=RepinStatus.OPEN,
                )
            )
            store._save_repin(
                RepinRequest(
                    repin_id="repin-expired",
                    direction_id="dir-pub-repin",
                    node_id=pub_child["node_id"],
                    parent_node_id=pub_parent["node_id"],
                    old_parent_tx_id="tx-old-2",
                    new_parent_tx_id="tx-new-2",
                    child_head_tx_id=pub_child["head_tx_id"],
                    requested_by="alice",
                    rationale="Expired public repin",
                    created_at=now - 100.0,
                    expires_at=now - 10.0,
                    status=RepinStatus.OPEN,
                )
            )
            store._save_repin(
                RepinRequest(
                    repin_id="repin-blind",
                    direction_id="dir-blind-repin",
                    node_id=blind_child["node_id"],
                    parent_node_id=blind_parent["node_id"],
                    old_parent_tx_id="tx-old-b",
                    new_parent_tx_id="tx-new-b",
                    child_head_tx_id=blind_child["head_tx_id"],
                    requested_by="alice",
                    rationale="Blinded repin",
                    created_at=now + 1.0,
                    expires_at=now + 600.0,
                    status=RepinStatus.OPEN,
                )
            )

        # Anonymous -> 401
        assert client.get("/api/v1/repins").status_code == 401

        # Admin sees all 3 repins; expired OPEN is projected as EXPIRED
        admin_all = client.get("/api/v1/repins", headers=admin_h)
        assert admin_all.status_code == 200, admin_all.text
        _validate_schema("RepinListResponse", admin_all.json())
        admin_by_id = {r["repin_id"]: r for r in admin_all.json()["items"]}
        assert set(admin_by_id) == {"repin-open", "repin-expired", "repin-blind"}
        assert admin_by_id["repin-expired"]["status"] == "EXPIRED"

        # Non-admin non-owner (bob) does NOT see blinded repin
        bob_all = client.get("/api/v1/repins", headers=bob_h)
        assert bob_all.status_code == 200
        assert {r["repin_id"] for r in bob_all.json()["items"]} == {
            "repin-open",
            "repin-expired",
        }
        assert blind_child["node_id"] not in bob_all.text
        assert "repin-blind" not in bob_all.text

        # Owner (alice) sees her own blinded repin
        alice_all = client.get("/api/v1/repins", headers=alice_h)
        assert alice_all.status_code == 200
        assert "repin-blind" in {r["repin_id"] for r in alice_all.json()["items"]}

        # Filtering by direction_id, status, node_id
        by_status = client.get(
            "/api/v1/repins",
            params={"direction_id": "dir-pub-repin", "status": "EXPIRED"},
            headers=bob_h,
        )
        assert [r["repin_id"] for r in by_status.json()["items"]] == ["repin-expired"]

        by_node = client.get(
            "/api/v1/repins",
            params={"node_id": pub_child["node_id"], "status": "OPEN"},
            headers=bob_h,
        )
        assert [r["repin_id"] for r in by_node.json()["items"]] == ["repin-open"]

        # Pagination
        p1 = client.get("/api/v1/repins", params={"limit": 1}, headers=bob_h).json()
        assert len(p1["items"]) == 1 and p1["next_cursor"] is not None
        p2 = client.get(
            "/api/v1/repins",
            params={"limit": 1, "cursor": p1["next_cursor"]},
            headers=bob_h,
        ).json()
        assert len(p2["items"]) == 1 and p2["next_cursor"] is None
        assert {p1["items"][0]["repin_id"], p2["items"][0]["repin_id"]} == {
            "repin-open",
            "repin-expired",
        }


def test_admin_endpoints_authz_scoped_pat_rejection_and_no_store(
    tmp_path: Path,
) -> None:
    app = _make_v02_app(tmp_path)
    admin_h = {"Authorization": "Bearer v02-admin-secret"}
    with TestClient(app) as client:
        _, contrib_h, _ = _invite_and_accept(
            client, admin_h, label="contrib", username="contrib"
        )
        # SYSTEM_ADMIN mints a scoped PAT -> MUST be rejected (403) on /api/v1/admin/*
        scoped_resp = client.post(
            "/api/v1/me/tokens",
            json={
                "label": "admin-scoped",
                "scopes": ["READ_OBSERVABILITY", "CREATE_INVITE"],
            },
            headers=admin_h,
        )
        assert scoped_resp.status_code == 201, scoped_resp.text
        scoped_admin_h = {"Authorization": f"Bearer {scoped_resp.json()['token']}"}

        get_endpoints = (
            ("/api/v1/admin/reputation", "AdminReputationResponse"),
            ("/api/v1/admin/reputation/ledger", "AdminRepLedgerResponse"),
            ("/api/v1/admin/reputation/pairs", "AdminRepPairsResponse"),
            ("/api/v1/admin/canaries/summary", "AdminCanariesSummaryResponse"),
            ("/api/v1/admin/scheduler", "AdminSchedulerResponse"),
            ("/api/v1/admin/users", "AdminUserListResponse"),
            ("/api/v1/admin/invites", "AdminInviteListResponse"),
        )
        for path, schema_name in get_endpoints:
            # Anonymous -> 401
            assert client.get(path).status_code == 401, path
            # Non-admin contributor -> 403
            assert client.get(path, headers=contrib_h).status_code == 403, path
            # Scoped PAT minted by SYSTEM_ADMIN -> 403
            assert client.get(path, headers=scoped_admin_h).status_code == 403, path
            # Unscoped SYSTEM_ADMIN -> 200 + Cache-Control: no-store + valid schema
            ok = client.get(path, headers=admin_h)
            assert ok.status_code == 200, f"{path}: {ok.text}"
            assert ok.headers.get("cache-control") == "no-store", path
            _validate_schema(schema_name, ok.json())

        # POST /api/v1/admin/users/{actor_id}/disable authz checks
        disable_path = "/api/v1/admin/users/contrib/disable"
        assert client.post(disable_path).status_code == 401
        assert client.post(disable_path, headers=contrib_h).status_code == 403
        assert client.post(disable_path, headers=scoped_admin_h).status_code == 403
        dis_ok = client.post(disable_path, headers=admin_h)
        assert dis_ok.status_code == 200, dis_ok.text
        assert dis_ok.headers.get("cache-control") == "no-store"
        _validate_schema("AdminDisableUserResponse", dis_ok.json())


def test_admin_canaries_summary_never_leaks_identities(tmp_path: Path) -> None:
    from avgrs.core.types import GateType

    app = _make_v02_app(tmp_path)
    admin_h = {"Authorization": "Bearer v02-admin-secret"}
    with TestClient(app) as client:
        _, alice_h, _ = _invite_and_accept(
            client, admin_h, label="alice", username="alice"
        )
        assert alice_h

        for did in ("dir-can-a", "dir-can-b"):
            d = _direction_payload(did)
            d["blind_review_leases"] = True
            assert (
                client.post(
                    "/api/v1/directions",
                    json=d,
                    headers={**admin_h, "Idempotency-Key": f"c-{did}"},
                ).status_code
                == 201
            )
            assert (
                client.post(
                    f"/api/v1/directions/{did}/approve",
                    json={},
                    headers={**admin_h, "Idempotency-Key": f"a-{did}"},
                ).status_code
                == 200
            )

        c1 = client.post(
            "/api/v1/_test/canaries",
            json={
                "direction_id": "dir-can-a",
                "payload": {"claim": "TOP_SECRET_CANARY_PAYLOAD_ALPHA"},
                "expected_verdict": "FAIL",
            },
        ).json()["canary_id"]
        c2 = client.post(
            "/api/v1/_test/canaries",
            json={
                "direction_id": "dir-can-a",
                "payload": {"claim": "TOP_SECRET_CANARY_PAYLOAD_BETA"},
                "expected_verdict": "PASS",
            },
        ).json()["canary_id"]
        c3 = client.post(
            "/api/v1/_test/canaries",
            json={
                "direction_id": "dir-can-b",
                "payload": {"claim": "TOP_SECRET_CANARY_PAYLOAD_GAMMA"},
                "expected_verdict": "FAIL",
            },
        ).json()["canary_id"]

        # Mark one canary inactive and record a canary slash + canary credit
        store = app.state.service._state_store
        now = app.state.service._clock.now()
        with store.transaction():
            store._db.execute("UPDATE canary_items SET active=0 WHERE node_id=?", (c2,))
        store.record_canary_verdict(
            sponsor_actor_id="alice",
            passed_canary=False,
            gate=GateType.SEMANTIC,
            now=now,
            node_id=c1,
        )
        store.record_canary_verdict(
            sponsor_actor_id="alice",
            passed_canary=True,
            gate=GateType.SEMANTIC,
            now=now,
            node_id=c2,
        )

        resp = client.get("/api/v1/admin/canaries/summary", headers=admin_h)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        _validate_schema("AdminCanariesSummaryResponse", data)
        assert data == {
            "total_registered": 3,
            "total_active": 2,
            "total_canary_slashes": 1,
            "total_canary_credits": 1,
            "by_direction": [
                {
                    "direction_id": "dir-can-a",
                    "registered_count": 2,
                    "active_count": 1,
                    "inactive_count": 1,
                },
                {
                    "direction_id": "dir-can-b",
                    "registered_count": 1,
                    "active_count": 1,
                    "inactive_count": 0,
                },
            ],
        }
        # STRICT SECURITY INVARIANT: zero canary identities, payloads, or verdicts
        raw = resp.text
        for secret in (
            c1,
            c2,
            c3,
            "TOP_SECRET_CANARY_PAYLOAD_ALPHA",
            "TOP_SECRET_CANARY_PAYLOAD_BETA",
            "TOP_SECRET_CANARY_PAYLOAD_GAMMA",
            "expected_verdict",
            "PASS",
            "FAIL",
        ):
            assert secret not in raw


def test_admin_users_invites_attribution_disable_and_legacy_migration(
    tmp_path: Path,
) -> None:
    import sqlite3

    from avgrs.service import SqliteTokenAuthPolicy

    # 1. Verify backward-compatible migration on a legacy DB missing new columns
    legacy_db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE users(
          actor_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
          roles TEXT NOT NULL, admin_direction_ids TEXT NOT NULL,
          created_at REAL NOT NULL, disabled_at REAL);
        CREATE TABLE api_tokens(
          token_id TEXT PRIMARY KEY, actor_id TEXT REFERENCES users(actor_id),
          token_hash TEXT UNIQUE NOT NULL, label TEXT NOT NULL, scopes TEXT,
          expires_at REAL, revoked_at REAL, last_used_at REAL,
          created_at REAL NOT NULL);
        CREATE TABLE invites(
          invite_hash TEXT PRIMARY KEY, label TEXT NOT NULL,
          roles TEXT NOT NULL,
          existing_actor_id TEXT REFERENCES users(actor_id),
          expires_at REAL NOT NULL, used_at REAL);
        INSERT INTO users
          VALUES('legacy-owner','Legacy','["SYSTEM_ADMIN"]','[]',100.0,NULL);
        INSERT INTO invites
          VALUES('legacyhash','old-inv','["CONTRIBUTOR"]',NULL,50.0,NULL);
        """
    )
    conn.commit()
    conn.close()

    legacy_store = SqliteStateStore(str(legacy_db))
    legacy_clock = DeterministicClock(state_store=legacy_store)
    policy = SqliteTokenAuthPolicy(state_store=legacy_store, clock=legacy_clock)
    # Re-initializing is idempotent
    policy = SqliteTokenAuthPolicy(state_store=legacy_store, clock=legacy_clock)
    legacy_admin = Actor("legacy-owner", frozenset({ActorRole.SYSTEM_ADMIN}))
    migrated_users = policy.list_users_admin(actor=legacy_admin)
    assert migrated_users["total_users"] == 1
    assert migrated_users["users"][0]["invited_by"] is None
    migrated_invites = policy.list_invites_admin(actor=legacy_admin)
    assert len(migrated_invites["invites"]) == 1
    assert migrated_invites["invites"][0]["created_by"] is None
    assert migrated_invites["invites"][0]["used_by_actor_id"] is None
    assert "invite_hash" not in json.dumps(migrated_invites)

    # 2. Full HTTP users/invites attribution, filtering, self-disable guard, idempotency
    app = _make_v02_app(tmp_path / "http")
    admin_h = {"Authorization": "Bearer v02-admin-secret"}
    with TestClient(app) as client:
        # Owner invites second admin (bob) and contributor (alice)
        _, bob_h, bob_code = _invite_and_accept(
            client,
            admin_h,
            label="invite-bob",
            username="bob",
            roles=["SYSTEM_ADMIN", "CONTRIBUTOR"],
        )
        _, alice_h, alice_code = _invite_and_accept(
            client, admin_h, label="invite-alice", username="alice"
        )
        # Bob invites carol
        _, carol_h, carol_code = _invite_and_accept(
            client, bob_h, label="invite-carol", username="carol"
        )
        # Owner creates an active unused invite and an invite that will expire
        active_inv_code = client.post(
            "/api/v1/admin/invites",
            json={
                "label": "pending-dave",
                "roles": ["CONTRIBUTOR"],
                "expires_in_sec": 3600,
            },
            headers=admin_h,
        ).json()["invite_code"]
        expiring_inv_code = client.post(
            "/api/v1/admin/invites",
            json={
                "label": "expiring-eve",
                "roles": ["CONTRIBUTOR"],
                "expires_in_sec": 10,
            },
            headers=bob_h,
        ).json()["invite_code"]
        client.post("/api/v1/_test/clock/advance", json={"seconds": 20})

        # Self-disable lockout guard -> 409
        self_dis = client.post("/api/v1/admin/users/owner/disable", headers=admin_h)
        assert self_dis.status_code == 409, self_dis.text

        # Unknown user -> 404
        unknown_dis = client.post(
            "/api/v1/admin/users/nobody/disable", headers=admin_h
        )
        assert unknown_dis.status_code == 404, unknown_dis.text

        # Disable alice + verify idempotency & PAT rejection
        dis1 = client.post("/api/v1/admin/users/alice/disable", headers=admin_h)
        assert dis1.status_code == 200, dis1.text
        _validate_schema("AdminDisableUserResponse", dis1.json())
        client.post("/api/v1/_test/clock/advance", json={"seconds": 50})
        dis2 = client.post("/api/v1/admin/users/alice/disable", headers=admin_h)
        assert dis2.status_code == 200
        assert dis2.json() == dis1.json()
        assert client.get("/api/v1/me", headers=alice_h).status_code == 401
        assert client.get("/api/v1/me", headers=carol_h).status_code == 200

        # List all users -> verify totals & attribution
        users_resp = client.get("/api/v1/admin/users", headers=admin_h)
        assert users_resp.status_code == 200, users_resp.text
        users_data = users_resp.json()
        _validate_schema("AdminUserListResponse", users_data)
        assert users_data["total_users"] == 4
        assert users_data["active_users"] == 3
        assert users_data["disabled_users"] == 1
        by_actor = {u["actor_id"]: u for u in users_data["users"]}
        assert by_actor["owner"]["invited_by"] is None
        assert by_actor["owner"]["invited_count"] == 2
        assert by_actor["owner"]["active_token_count"] == 1
        assert by_actor["bob"]["invited_by"] == "owner"
        assert by_actor["bob"]["invited_count"] == 1
        assert by_actor["carol"]["invited_by"] == "bob"
        assert by_actor["alice"]["disabled_at"] == dis1.json()["disabled_at"]

        # Filter users by invited_by -> platform-wide totals remain unchanged!
        by_bob = client.get(
            "/api/v1/admin/users", params={"invited_by": "bob"}, headers=admin_h
        ).json()
        _validate_schema("AdminUserListResponse", by_bob)
        assert by_bob["total_users"] == 4
        assert by_bob["active_users"] == 3
        assert by_bob["disabled_users"] == 1
        assert [u["actor_id"] for u in by_bob["users"]] == ["carol"]

        # List all invites -> verify statuses, attribution, and zero secret leakage
        inv_resp = client.get("/api/v1/admin/invites", headers=admin_h)
        assert inv_resp.status_code == 200, inv_resp.text
        inv_data = inv_resp.json()
        _validate_schema("AdminInviteListResponse", inv_data)
        assert "invite_hash" not in inv_resp.text
        for code in (
            bob_code,
            alice_code,
            carol_code,
            active_inv_code,
            expiring_inv_code,
        ):
            assert code not in inv_resp.text
            assert code.partition(".")[0] not in inv_resp.text

        inv_by_label = {i["label"]: i for i in inv_data["invites"]}
        assert inv_by_label["invite-alice"]["status"] == "used"
        assert inv_by_label["invite-alice"]["created_by"] == "owner"
        assert inv_by_label["invite-alice"]["used_by_actor_id"] == "alice"
        assert inv_by_label["pending-dave"]["status"] == "active"
        assert inv_by_label["pending-dave"]["used_by_actor_id"] is None
        assert inv_by_label["expiring-eve"]["status"] == "expired"
        assert inv_by_label["expiring-eve"]["created_by"] == "bob"

        # Filter invites by created_by
        bob_invs = client.get(
            "/api/v1/admin/invites", params={"created_by": "bob"}, headers=admin_h
        ).json()
        assert {i["label"] for i in bob_invs["invites"]} == {
            "invite-carol",
            "expiring-eve",
        }


def test_admin_scheduler_reputation_ledger_and_pairs_snapshot(tmp_path: Path) -> None:
    app = _make_v02_app(tmp_path)
    admin_h = {"Authorization": "Bearer v02-admin-secret"}
    with TestClient(app) as client:
        _, proposer_h, _ = _invite_and_accept(
            client, admin_h, label="proposer", username="proposer"
        )
        _, auditor_h, _ = _invite_and_accept(
            client, admin_h, label="auditor", username="auditor"
        )
        _, evidencer_h, _ = _invite_and_accept(
            client, admin_h, label="evidencer", username="evidencer"
        )
        _, rev1_h, _ = _invite_and_accept(
            client, admin_h, label="rev1", username="rev1"
        )
        _, rev2_h, _ = _invite_and_accept(
            client, admin_h, label="rev2", username="rev2"
        )

        # Create a k=2 acceptance direction
        d = _direction_payload("dir-k2")
        d["required_acceptance_count"] = 2
        d["role_separation_mode"] = "STRICT_NODE"
        assert (
            client.post(
                "/api/v1/directions",
                json=d,
                headers={**admin_h, "Idempotency-Key": "c-dir-k2"},
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/directions/dir-k2/approve",
                json={},
                headers={**admin_h, "Idempotency-Key": "a-dir-k2"},
            ).status_code
            == 200
        )

        # Zero rep for everyone except auditor first so auditor deterministically draws
        for aid in ("owner", "proposer", "evidencer", "rev1", "rev2"):
            client.post(
                "/api/v1/_test/reputation",
                json={"sponsor_actor_id": aid, "rep": 0.0},
            )
        client.post(
            "/api/v1/_test/reputation",
            json={"sponsor_actor_id": "auditor", "rep": 25.0},
        )

        node = client.post(
            "/api/v1/directions/dir-k2/nodes",
            json={
                "lineage_kind": "NOVEL",
                "parents": [],
                "payload": {"claim": "k=2 quorum test"},
            },
            headers={**proposer_h, "Idempotency-Key": "n-k2"},
        ).json()
        nid = node["node_id"]

        # Claim SEMANTIC_AUDIT -> creates an active work_assignment
        aud_claim = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "aud-w",
                "work_kind": "SEMANTIC_AUDIT",
                "direction_ids": ["dir-k2"],
            },
            headers=auditor_h,
        )
        assert aud_claim.status_code == 200, aud_claim.text
        aud_lease = aud_claim.json()

        # Scheduler snapshot shows the active CLAIMED assignment
        snap1 = client.get("/api/v1/admin/scheduler", headers=admin_h)
        assert snap1.status_code == 200, snap1.text
        _validate_schema("AdminSchedulerResponse", snap1.json())
        assert any(
            a["item_id"] == nid
            and a["work_kind"] == "SEMANTIC_AUDIT"
            and a["assigned_sponsor_id"] == "auditor"
            and a["status"] == "CLAIMED"
            for a in snap1.json()["assignments"]
        )

        # Complete audit and evidence
        assert (
            client.post(
                f"/api/v1/leases/{aud_lease['lease_id']}/submit",
                json={
                    "claim_token": aud_lease["claim_token"],
                    "verdict": "PASS",
                    "reason_code": "OK",
                    "rubric_receipt": {"ok": True},
                },
                headers={**auditor_h, "Idempotency-Key": "sub-aud-k2"},
            ).status_code
            == 200
        )
        ev_lease = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "ev-w",
                "work_kind": "EVIDENCE_RUN",
                "direction_ids": ["dir-k2"],
            },
            headers=evidencer_h,
        ).json()
        assert (
            client.post(
                f"/api/v1/leases/{ev_lease['lease_id']}/submit",
                json={
                    "claim_token": ev_lease["claim_token"],
                    "evidence_payload": {"score": 0.99},
                    "output_artifacts": [],
                    "receipt": {"ok": True},
                },
                headers={**evidencer_h, "Idempotency-Key": "sub-ev-k2"},
            ).status_code
            == 200
        )

        # Enable only rev1 to cast the 1st of 2 acceptance votes (PENDING quorum)
        client.post(
            "/api/v1/_test/reputation",
            json={"sponsor_actor_id": "auditor", "rep": 0.0},
        )
        client.post(
            "/api/v1/_test/reputation",
            json={"sponsor_actor_id": "rev1", "rep": 20.0},
        )
        rev1_lease = client.post(
            "/api/v1/leases/claim",
            json={
                "worker_id": "rev1-w",
                "work_kind": "ACCEPTANCE_REVIEW",
                "direction_ids": ["dir-k2"],
            },
            headers=rev1_h,
        ).json()
        rev1_sub = client.post(
            f"/api/v1/leases/{rev1_lease['lease_id']}/submit",
            json={
                "claim_token": rev1_lease["claim_token"],
                "verdict": "PASS",
                "reason_code": "LOOKS_GOOD",
                "review_receipt": {"ok": True},
            },
            headers={**rev1_h, "Idempotency-Key": "sub-rev1-k2"},
        )
        assert rev1_sub.status_code == 200, rev1_sub.text
        assert rev1_sub.json()["gate_outcome"] == "PENDING"

        # Add a rollback exclusion row to verify rollback_exclusions output
        store = app.state.service._state_store
        with store.transaction():
            store._db.execute(
                "INSERT INTO rollback_exclusions(node,tx,sponsor) VALUES(?,?,?)",
                (nid, "tx-voided-1", "auditor"),
            )

        # Scheduler snapshot shows rollback_exclusions AND pending k=2 quorum entry
        snap2 = client.get("/api/v1/admin/scheduler", headers=admin_h)
        assert snap2.status_code == 200, snap2.text
        s2 = snap2.json()
        _validate_schema("AdminSchedulerResponse", s2)
        assert s2["rollback_exclusions"] == [
            {"node_id": nid, "tx_id": "tx-voided-1", "sponsor_actor_id": "auditor"}
        ]
        assert len(s2["pending_quorum"]) == 1
        pq = s2["pending_quorum"][0]
        assert pq["node_id"] == nid
        assert pq["direction_id"] == "dir-k2"
        assert pq["required_acceptance_count"] == 2
        assert pq["votes_count"] == 1
        assert pq["pass_count"] == 1
        assert pq["fail_count"] == 0
        assert len(pq["reviewers"]) == 1
        assert pq["reviewers"][0]["actor_id"] == "rev1"
        assert pq["reviewers"][0]["verdict"] == "PASS"

        # Admin reputation overview, ledger pagination/filtering, and pair stats
        rep_resp = client.get("/api/v1/admin/reputation", headers=admin_h)
        assert rep_resp.status_code == 200
        rep_data = rep_resp.json()
        _validate_schema("AdminReputationResponse", rep_data)
        assert rep_data["reputation_config"] is not None
        assert rep_data["scheduler_config"] is not None
        assert isinstance(rep_data["epoch_id"], int)
        # Sorted by rep DESC, sponsor_actor_id ASC -> rev1 (20.0) first
        assert rep_data["sponsors"][0]["sponsor_actor_id"] == "rev1"

        # Ledger filtering + cursor pagination
        ledger_all = client.get(
            "/api/v1/admin/reputation/ledger",
            params={"sponsor_actor_id": "auditor", "kind": "SEMANTIC"},
            headers=admin_h,
        )
        assert ledger_all.status_code == 200
        _validate_schema("AdminRepLedgerResponse", ledger_all.json())
        assert len(ledger_all.json()["items"]) >= 1
        assert all(
            item["sponsor_actor_id"] == "auditor" and item["kind"] == "SEMANTIC"
            for item in ledger_all.json()["items"]
        )

        lp1 = client.get(
            "/api/v1/admin/reputation/ledger", params={"limit": 2}, headers=admin_h
        ).json()
        assert len(lp1["items"]) == 2 and lp1["next_cursor"] is not None
        lp2 = client.get(
            "/api/v1/admin/reputation/ledger",
            params={"limit": 2, "cursor": lp1["next_cursor"]},
            headers=admin_h,
        ).json()
        assert lp2["items"]
        assert lp1["items"][-1]["id"] > lp2["items"][0]["id"]

        # Pair stats shows (auditor, proposer) interaction
        pairs = client.get("/api/v1/admin/reputation/pairs", headers=admin_h)
        assert pairs.status_code == 200
        pairs_data = pairs.json()
        _validate_schema("AdminRepPairsResponse", pairs_data)
        assert pairs_data["epoch_id"] == rep_data["epoch_id"]
        assert any(
            item["sponsor_a"] == "auditor"
            and item["sponsor_b"] == "proposer"
            and item["count"] >= 1
            for item in pairs_data["items"]
        )
