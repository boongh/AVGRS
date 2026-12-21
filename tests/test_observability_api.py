"""Focused pytest suite for v0.1.1 Observability, Audit, SSE, and CORS APIs."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from avgrs.protocol.schemas import COMPONENT_SCHEMAS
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
        assert released[0]["details"]["retry_after_sec"] == 15.0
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
