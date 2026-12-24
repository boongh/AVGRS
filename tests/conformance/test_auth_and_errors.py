"""HTTP black-box conformance tests for Auth, Errors, Pagination, and Test Clock.

Covers Stage 4.1 (Gate 0 ingress `AuthPolicy`: `UNAUTHORIZED`, `FORBIDDEN`,
`RATE_LIMITED`), Stage 5.1 (canonical `{"error": {"code", "message", "details"}}`
envelope across all HTTP error classes, cursor pagination stability & validation,
and deterministic `--test-clock` contract + production guard), and lease
`INVALID_CLAIM_TOKEN` ownership checks.

Zero imports from `src/avgrs` are permitted.
"""

from __future__ import annotations

import os
from collections.abc import Callable

import pytest

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    assert_error,
    claim_lease_ok,
    create_accepted_node,
    get_clock,
    idempotency_key,
    make_direction_payload,
    register_active_direction,
    submit_proposal,
    unique_id,
)


def _paginate_all(
    client: ApiClient,
    path: str,
    *,
    params: dict[str, object] | None = None,
    limit: int = 2,
    max_pages: int = 50,
) -> tuple[list[dict[str, object]], int]:
    """Walk cursor-paginated endpoint until `next_cursor is None`."""
    collected: list[dict[str, object]] = []
    cursor: str | None = None
    pages = 0
    for _ in range(max_pages):
        query: dict[str, object] = dict(params) if params is not None else {}
        query["limit"] = limit
        if cursor is not None:
            query["cursor"] = cursor
        resp = client.get(path, params=query, auth=False)
        assert resp.status == 200, f"GET {path} failed ({resp.status}): {resp.text()}"
        body = resp.json_dict()
        assert set(body.keys()) >= {"items", "next_cursor"}
        items = body["items"]
        assert isinstance(items, list)
        assert len(items) <= limit
        collected.extend(items)
        pages += 1
        next_cursor = body["next_cursor"]
        if next_cursor is None:
            return collected, pages
        assert isinstance(next_cursor, str) and len(next_cursor) > 0
        cursor = next_cursor
    raise AssertionError(f"Pagination on {path} did not terminate in {max_pages} pages")


# ---------------------------------------------------------------------------
# 1. UNAUTHORIZED (401) & Public Read Access
# ---------------------------------------------------------------------------


def test_unauthorized_on_missing_invalid_or_malformed_credentials(
    anon_client: ApiClient,
    invalid_token_client: ApiClient,
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
) -> None:
    """Mutating endpoints require valid Bearer auth and return 401 UNAUTHORIZED."""
    direction = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_id = str(direction["direction_id"])
    node = submit_proposal(proposer_client, dir_id)
    node_id = str(node["node_id"])
    _, ver = advance_node_to_verified_inline(dir_id, auditor_client)
    ver_tx_id = str(ver["tx_ids"][0])

    # Missing Authorization header (anon_client) and invalid token both yield 401.
    for client in (anon_client, invalid_token_client):
        assert_error(
            client.post(f"{API_PREFIX}/directions", json_body=make_direction_payload()),
            401,
            "UNAUTHORIZED",
        )
        assert_error(
            client.post(f"{API_PREFIX}/directions/{dir_id}/approve", json_body={}),
            401,
            "UNAUTHORIZED",
        )
        assert_error(
            client.patch(
                f"{API_PREFIX}/directions/{dir_id}/config",
                json_body={"description": "unauth"},
            ),
            401,
            "UNAUTHORIZED",
        )
        assert_error(
            client.post(
                f"{API_PREFIX}/artifacts",
                raw_body=b"unauth-bytes",
                headers={"Content-Type": "application/octet-stream"},
            ),
            401,
            "UNAUTHORIZED",
        )
        assert_error(
            client.post(
                f"{API_PREFIX}/directions/{dir_id}/nodes",
                json_body={
                    "lineage_kind": "NOVEL",
                    "parents": [],
                    "payload": {"claim": "unauth"},
                },
            ),
            401,
            "UNAUTHORIZED",
        )
        assert_error(
            client.post(
                f"{API_PREFIX}/leases/claim",
                json_body={"work_kind": "EVIDENCE_RUN", "worker_id": "w-unauth"},
            ),
            401,
            "UNAUTHORIZED",
        )
        assert_error(
            client.post(
                f"{API_PREFIX}/nodes/{node_id}/disputes",
                json_body={
                    "target_tx_id": ver_tx_id,
                    "reason_code": "UNAUTH",
                    "rationale": "No token",
                },
            ),
            401,
            "UNAUTHORIZED",
        )

    # Malformed Authorization headers (non-Bearer scheme or empty token) -> 401.
    for bad_header in ("Basic dXNlcjpwYXNz", "Bearer ", "Token abc123"):
        resp = anon_client.post(
            f"{API_PREFIX}/directions",
            json_body=make_direction_payload(),
            headers={"Authorization": bad_header},
            auth=False,
        )
        assert_error(resp, 401, "UNAUTHORIZED")

    # Public read endpoints work without credentials.
    for path in (
        f"{API_PREFIX}/health",
        f"{API_PREFIX}/directions",
        f"{API_PREFIX}/directions/{dir_id}",
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        f"{API_PREFIX}/directions/{dir_id}/graph",
        f"{API_PREFIX}/nodes/{node_id}",
        f"{API_PREFIX}/nodes/{node_id}/events",
        f"{API_PREFIX}/edges",
        f"{API_PREFIX}/disputes",
    ):
        resp = anon_client.get(path, auth=False)
        assert resp.status == 200, f"Public GET {path} failed: {resp.text()}"


def advance_node_to_verified_inline(
    direction_id: str,
    auditor_client: ApiClient,
) -> tuple[dict[str, object], dict[str, object]]:
    lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[direction_id],
        worker_id="auth-test-auditor",
    )
    resp = auditor_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "verdict": "PASS",
            "rubric_receipt": {"ok": True},
        },
        idem_key=idempotency_key("auth-sem"),
    )
    assert resp.status == 200, resp.text()
    return lease, resp.json_dict()


# ---------------------------------------------------------------------------
# 2. FORBIDDEN (403) & INVALID_CLAIM_TOKEN (403)
# ---------------------------------------------------------------------------


def test_forbidden_on_admin_direction_actions_and_invalid_claim_token(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    unprivileged_client: ApiClient,
) -> None:
    """Non-admins receive 403 FORBIDDEN; bad lease claim_tokens get 403."""
    # Create a fresh Direction (may start PENDING_APPROVAL or ACTIVE).
    pending_payload = make_direction_payload(title="Admin Authz Check")
    create_resp = proposer_client.post(
        f"{API_PREFIX}/directions", json_body=pending_payload
    )
    assert create_resp.status == 201, create_resp.text()
    dir_id = str(create_resp.json_dict()["direction_id"])

    # Unprivileged non-admin actor is FORBIDDEN from approve/deny/archive/config.
    for action in ("approve", "deny", "archive"):
        resp = unprivileged_client.post(
            f"{API_PREFIX}/directions/{dir_id}/{action}",
            json_body={"reason": "unauthorized attempt"},
        )
        assert_error(resp, 403, "FORBIDDEN")

    patch_resp = unprivileged_client.patch(
        f"{API_PREFIX}/directions/{dir_id}/config",
        json_body={"description": "hijacked"},
    )
    assert_error(patch_resp, 403, "FORBIDDEN")

    # Activate Direction legitimately and claim a SEMANTIC_AUDIT lease.
    active_dir = register_active_direction(
        admin_client, proposer_client=proposer_client
    )
    active_dir_id = str(active_dir["direction_id"])
    submit_proposal(proposer_client, active_dir_id)
    lease = claim_lease_ok(
        auditor_client, "SEMANTIC_AUDIT", direction_ids=[active_dir_id]
    )
    lease_id = str(lease["lease_id"])

    # Wrong claim_token on RENEW, SUBMIT, and RELEASE -> 403 INVALID_CLAIM_TOKEN.
    assert_error(
        auditor_client.post(
            f"{API_PREFIX}/leases/{lease_id}/renew",
            json_body={"claim_token": "wrong-claim-token"},
        ),
        403,
        "INVALID_CLAIM_TOKEN",
    )
    assert_error(
        auditor_client.post(
            f"{API_PREFIX}/leases/{lease_id}/submit",
            json_body={
                "claim_token": "wrong-claim-token",
                "verdict": "PASS",
                "rubric_receipt": {"ok": True},
            },
            idem_key=idempotency_key("bad-tok"),
        ),
        403,
        "INVALID_CLAIM_TOKEN",
    )
    assert_error(
        auditor_client.post(
            f"{API_PREFIX}/leases/{lease_id}/release",
            json_body={"claim_token": "wrong-claim-token", "reason": "bad token"},
        ),
        403,
        "INVALID_CLAIM_TOKEN",
    )

    # Another authenticated actor trying to use auditor's valid lease -> 403.
    hijack = unprivileged_client.post(
        f"{API_PREFIX}/leases/{lease_id}/renew",
        json_body={"claim_token": lease["claim_token"]},
    )
    assert hijack.status == 403, hijack.text()
    assert hijack.error_code() in ("FORBIDDEN", "INVALID_CLAIM_TOKEN")


# ---------------------------------------------------------------------------
# 3. RATE_LIMITED (429) & Deterministic Refill Recovery
# ---------------------------------------------------------------------------


def test_rate_limited_returns_429_canonical_envelope_and_recovers(
    base_url: str,
    unprivileged_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Bursting an actor's quota triggers 429 RATE_LIMITED and recovers after refill."""
    dedicated_token = os.environ.get("AVGRS_RATE_LIMITED_TOKEN")
    probe_client = (
        ApiClient(base_url, token=dedicated_token)
        if dedicated_token
        else unprivileged_client
    )
    max_attempts = int(os.environ.get("AVGRS_RATE_LIMIT_MAX_ATTEMPTS", "500"))

    rate_limited_resp = None
    for _ in range(max_attempts):
        resp = probe_client.post(
            f"{API_PREFIX}/artifacts",
            raw_body=b"rl-probe",
            headers={"Content-Type": "application/octet-stream"},
        )
        if resp.status == 429:
            rate_limited_resp = resp
            break
        assert resp.status in (200, 201), (
            f"Unexpected status while probing rate limit ({resp.status}): {resp.text()}"
        )

    assert rate_limited_resp is not None, (
        f"Server did not return 429 RATE_LIMITED after {max_attempts} rapid requests."
    )
    assert_error(rate_limited_resp, 429, "RATE_LIMITED")

    # Advancing --test-clock refills the token bucket deterministically.
    advance_clock(anon_client, 120.0)
    recovered = probe_client.post(
        f"{API_PREFIX}/artifacts",
        raw_body=b"rl-probe",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert recovered.status in (200, 201), (
        f"Expected recovery after clock refill, got {recovered.status}: "
        f"{recovered.text()}"
    )


# ---------------------------------------------------------------------------
# 4. Canonical {"error": {"code", "message", "details"}} Envelope Matrix
# ---------------------------------------------------------------------------


def test_canonical_error_envelope_across_error_classes(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Verify exact Stage 5.1 error envelope across 400, 404, and 409 errors."""
    direction = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_id = str(direction["direction_id"])

    # 404 NOT_FOUND across primary resource endpoints.
    missing_sha = "0" * 64
    for path in (
        f"{API_PREFIX}/directions/{unique_id('no-dir')}",
        f"{API_PREFIX}/nodes/{unique_id('no-node')}",
        f"{API_PREFIX}/nodes/{unique_id('no-node')}/events",
        f"{API_PREFIX}/disputes/{unique_id('no-disp')}",
        f"{API_PREFIX}/artifacts/{missing_sha}",
    ):
        assert_error(anon_client.get(path, auth=False), 404, "NOT_FOUND")

    assert_error(
        proposer_client.post(
            f"{API_PREFIX}/leases/{unique_id('no-lease')}/renew",
            json_body={"claim_token": "tok"},
        ),
        404,
        "NOT_FOUND",
    )

    # 400 SCHEMA_VALIDATION_FAILED on invalid JSON payloads.
    assert_error(
        proposer_client.post(f"{API_PREFIX}/directions", json_body={"title": ""}),
        400,
        "SCHEMA_VALIDATION_FAILED",
    )
    assert_error(
        proposer_client.post(
            f"{API_PREFIX}/directions/{dir_id}/nodes",
            json_body={"lineage_kind": "NOVEL", "parents": [], "payload": {}},
        ),
        400,
        "SCHEMA_VALIDATION_FAILED",
    )

    # 400 IMMUTABLE_FIELD on PATCH /directions/{id}/config.
    assert_error(
        admin_client.patch(
            f"{API_PREFIX}/directions/{dir_id}/config",
            json_body={"hypothesis_schema": {"type": "object"}},
        ),
        400,
        "IMMUTABLE_FIELD",
    )

    # 409 INVALID_TRANSITION when approving an already-ACTIVE Direction.
    assert_error(
        admin_client.post(
            f"{API_PREFIX}/directions/{dir_id}/approve",
            json_body={"reason": "double approve"},
        ),
        409,
        "INVALID_TRANSITION",
    )

    # 409 IDEMPOTENCY_CONFLICT when reusing Idempotency-Key with a different body.
    idem = idempotency_key("env-conflict")
    p1 = make_direction_payload(title="First Title")
    r1 = proposer_client.post(f"{API_PREFIX}/directions", json_body=p1, idem_key=idem)
    assert r1.status == 201, r1.text()
    p2 = make_direction_payload(title="Different Title")
    r2 = proposer_client.post(f"{API_PREFIX}/directions", json_body=p2, idem_key=idem)
    assert_error(r2, 409, "IDEMPOTENCY_CONFLICT")


# ---------------------------------------------------------------------------
# 5. Cursor Pagination Across List Endpoints + Validation
# ---------------------------------------------------------------------------


def test_cursor_pagination_completeness_stability_and_validation(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Cursor pagination yields exact union without duplicates and rejects bad args."""
    direction = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_id = str(direction["direction_id"])

    # Create 5 ACCEPTED nodes citing a shared unique ExternalRef and emitting disputes.
    ref_suffix = str(int(unique_id("pg")[-6:], 16) % 90000 + 10000)
    shared_ref = f"arxiv:2402.{ref_suffix}"

    target = create_accepted_node(
        dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        primary_score=0.50,
    )
    target_id = str(target["node_id"])

    created_ids: list[str] = [target_id]
    dispute_ids: list[str] = []
    for i in range(4):
        node = create_accepted_node(
            dir_id,
            proposer_client=proposer_client,
            auditor_client=auditor_client,
            evidencer_client=evidencer_client,
            reviewer_client=reviewer_client,
            primary_score=0.60 + i * 0.05,
            acceptance_edges=[{"target_node_id": target_id, "relation": "SUPPORTS"}],
            external_refs=[shared_ref],
        )
        nid = str(node["node_id"])
        created_ids.append(nid)
        d_resp = disputer_client.post(
            f"{API_PREFIX}/nodes/{nid}/disputes",
            json_body={
                "target_tx_id": str(node["head_tx_id"]),
                "reason_code": f"PAGE_DISP_{i}",
                "rationale": "Testing dispute cursor pagination.",
            },
        )
        assert d_resp.status == 201, d_resp.text()
        dispute_ids.append(str(d_resp.json_dict()["dispute_id"]))

    # 1) Paginate GET /directions/{id}/nodes (5 items, limit=2 -> 3 pages).
    nodes_all, node_pages = _paginate_all(
        anon_client, f"{API_PREFIX}/directions/{dir_id}/nodes", limit=2
    )
    assert node_pages == 3
    node_id_list = [str(n["node_id"]) for n in nodes_all]
    assert len(node_id_list) == len(set(node_id_list)) == 5
    assert set(node_id_list) == set(created_ids)

    # 2) Paginate GET /directions/{id}/frontier?sort_by=primary_score (limit=2).
    frontier_all, f_pages = _paginate_all(
        anon_client,
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        params={"sort_by": "primary_score"},
        limit=2,
    )
    assert f_pages == 3
    f_scores = [float(n["metrics"]["primary_score"]) for n in frontier_all]
    assert f_scores == sorted(f_scores, reverse=True)
    assert {str(n["node_id"]) for n in frontier_all} == set(created_ids)

    # 3) Paginate GET /edges?relation=SUPPORTS&direction_id=... (4 edges, limit=2).
    edges_all, e_pages = _paginate_all(
        anon_client,
        f"{API_PREFIX}/edges",
        params={"relation": "SUPPORTS", "direction_id": dir_id},
        limit=2,
    )
    assert e_pages >= 2
    assert len(edges_all) == 4
    assert len({str(e["source_node_id"]) for e in edges_all}) == 4

    # 4) Paginate GET /disputes?direction_id=... (4 disputes, limit=2).
    disps_all, d_pages = _paginate_all(
        anon_client,
        f"{API_PREFIX}/disputes",
        params={"direction_id": dir_id},
        limit=2,
    )
    assert d_pages >= 2
    assert {str(d["dispute_id"]) for d in disps_all} == set(dispute_ids)

    # 5) Paginate GET /external-refs?uri=... (4 citing nodes, limit=2).
    refs_all, r_pages = _paginate_all(
        anon_client,
        f"{API_PREFIX}/external-refs",
        params={"uri": shared_ref},
        limit=2,
    )
    assert r_pages >= 2
    assert len(refs_all) == 4
    assert len({str(h["node_id"]) for h in refs_all}) == 4

    # 6) Paginate GET /directions with limit=1 (at least 1 page, no duplicates).
    dirs_p1 = anon_client.get(
        f"{API_PREFIX}/directions", params={"limit": 1}, auth=False
    )
    assert dirs_p1.status == 200, dirs_p1.text()
    assert len(dirs_p1.json_dict()["items"]) == 1

    # 7) Concurrent insert stability: adding a new node mid-pagination never duplicates
    #    items already returned on page 1.
    page1_resp = anon_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes", params={"limit": 2}, auth=False
    )
    assert page1_resp.status == 200
    page1 = page1_resp.json_dict()
    page1_ids = [str(n["node_id"]) for n in page1["items"]]
    assert page1["next_cursor"] is not None

    submit_proposal(proposer_client, dir_id)

    seen = list(page1_ids)
    cursor = str(page1["next_cursor"])
    while True:
        nxt = anon_client.get(
            f"{API_PREFIX}/directions/{dir_id}/nodes",
            params={"limit": 2, "cursor": cursor},
            auth=False,
        )
        assert nxt.status == 200, nxt.text()
        body = nxt.json_dict()
        seen.extend(str(n["node_id"]) for n in body["items"])
        if body["next_cursor"] is None:
            break
        cursor = str(body["next_cursor"])
    assert len(seen) == len(set(seen)), (
        f"Duplicate items under concurrent write: {seen}"
    )
    assert set(created_ids).issubset(set(seen))

    # 8) Invalid limit & malformed cursor -> 400 SCHEMA_VALIDATION_FAILED.
    for bad_limit in (0, -5, 201):
        bad_lim_resp = anon_client.get(
            f"{API_PREFIX}/directions/{dir_id}/nodes",
            params={"limit": bad_limit},
            auth=False,
        )
        assert_error(bad_lim_resp, 400, "SCHEMA_VALIDATION_FAILED")

    bad_cur_resp = anon_client.get(
        f"{API_PREFIX}/directions/{dir_id}/nodes",
        params={"cursor": "!!!not-a-valid-cursor!!!"},
        auth=False,
    )
    assert_error(bad_cur_resp, 400, "SCHEMA_VALIDATION_FAILED")


# ---------------------------------------------------------------------------
# 6. Deterministic --test-clock Contract & Optional Production Guard
# ---------------------------------------------------------------------------


def test_deterministic_test_clock_contract(
    anon_client: ApiClient,
    server_health: dict[str, object],
) -> None:
    """Verify /health test_clock_enabled, GET /_test/clock, no-op advance(0),
    monotonic advance, and negative rejection (Item 20 / Clarification 4)."""
    assert server_health["status"] == "ok"
    assert isinstance(server_health["protocol_version"], str)
    assert isinstance(server_health["schema_version"], str)
    assert server_health["test_clock_enabled"] is True

    # GET /api/v1/_test/clock reads current logical clock without mutating it.
    read0 = get_clock(anon_client)
    t_read0 = float(read0["now"])

    # Zero-second advance is a valid no-op read matching GET /_test/clock.
    t0_data = advance_clock(anon_client, 0.0)
    t0 = float(t0_data["now"])
    assert float(t0_data["advanced_by"]) == pytest.approx(0.0)
    assert t0 == pytest.approx(t_read0, abs=1e-6)

    # Fractional positive advance moves clock deterministically.
    t1_data = advance_clock(anon_client, 42.5)
    t1 = float(t1_data["now"])
    assert float(t1_data["advanced_by"]) == pytest.approx(42.5)
    assert t1 == pytest.approx(t0 + 42.5, abs=1e-3)
    assert float(get_clock(anon_client)["now"]) == pytest.approx(t1, abs=1e-6)

    # Sequential advances accumulate monotonically.
    t2_data = advance_clock(anon_client, 17.5)
    t2 = float(t2_data["now"])
    assert t2 == pytest.approx(t1 + 17.5, abs=1e-3)
    assert float(get_clock(anon_client)["now"]) == pytest.approx(t2, abs=1e-6)

    # Negative clock advance is strictly forbidden (400 SCHEMA_VALIDATION_FAILED).
    neg_resp = anon_client.post(
        f"{API_PREFIX}/_test/clock/advance",
        json_body={"seconds": -1.0},
        auth=False,
    )
    assert_error(neg_resp, 400, "SCHEMA_VALIDATION_FAILED")


def test_production_clock_guard_when_prod_url_configured() -> None:
    """When AVGRS_PROD_BASE_URL is set (no --test-clock), both GET /_test/clock
    and POST /_test/clock/advance return 404 NOT_FOUND."""
    prod_url = os.environ.get("AVGRS_PROD_BASE_URL", "").strip()
    if not prod_url:
        pytest.skip("Set AVGRS_PROD_BASE_URL to verify production --test-clock guard.")

    prod_client = ApiClient(prod_url, token=None, timeout=5.0)
    health_resp = prod_client.get(f"{API_PREFIX}/health", auth=False)
    assert health_resp.status == 200, health_resp.text()
    assert health_resp.json_dict()["test_clock_enabled"] is False

    get_clock_resp = prod_client.get(f"{API_PREFIX}/_test/clock", auth=False)
    assert_error(get_clock_resp, 404, "NOT_FOUND")

    clock_resp = prod_client.post(
        f"{API_PREFIX}/_test/clock/advance",
        json_body={"seconds": 10.0},
        auth=False,
    )
    assert_error(clock_resp, 404, "NOT_FOUND")


def test_item20_test_clock_and_deadlines_persist_across_server_restart(
    restart_server: Callable[[], None],
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """Item 20: Logical clock, stage deadlines, and lease expirations persist
    unchanged across server restarts against the same persistent state and expire
    deterministically at their exact boundaries (runs when AVGRS_RESTART_CMD is set)."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        stage_ttls={
            "proposal_sec": 300.0,
            "verified_sec": 600.0,
            "evidenced_sec": 600.0,
        },
        max_lease_ttl=120.0,
    )
    dir_id = str(direction["direction_id"])

    node = submit_proposal(proposer_client, dir_id)
    node_id = str(node["node_id"])
    stage_deadline = float(node["stage_deadline"])

    lease = claim_lease_ok(
        auditor_client,
        "SEMANTIC_AUDIT",
        direction_ids=[dir_id],
        requested_ttl_sec=120.0,
        worker_id="item20-restart-auditor",
    )
    lease_id = str(lease["lease_id"])
    claim_token = str(lease["claim_token"])
    lease_until = float(lease["lease_until"])

    # Advance simulated time by 50s (before both lease_until and stage_deadline).
    advance_clock(anon_client, 50.0)
    t_before_restart = float(get_clock(anon_client)["now"])
    assert t_before_restart < lease_until < stage_deadline

    # Restart server against the same DB, blob root, and persisted logical clock.
    restart_server()

    # Logical clock neither rewound nor advanced during restart.
    t_after_restart = float(get_clock(anon_client)["now"])
    assert t_after_restart == pytest.approx(t_before_restart, abs=1e-3)
    noop_after = advance_clock(anon_client, 0.0)
    assert float(noop_after["now"]) == pytest.approx(t_before_restart, abs=1e-3)
    assert float(noop_after["advanced_by"]) == pytest.approx(0.0)

    # Node stage & absolute stage_deadline persisted identically across restart.
    node_after = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}", auth=False
    ).json_dict()
    assert node_after["effective_stage"] == "PROPOSAL"
    assert float(node_after["stage_deadline"]) == pytest.approx(
        stage_deadline, abs=1e-3
    )
    assert node_after["active_lease_count"] == 1

    # Advance to 1s before lease_until -> lease still active.
    to_pre_lease = max(0.0, (lease_until - t_after_restart) - 1.0)
    advance_clock(anon_client, to_pre_lease)
    pre_lease_node = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}", auth=False
    ).json_dict()
    assert pre_lease_node["active_lease_count"] == 1

    # Cross exact lease_until boundary -> lease derives LEASE_EXPIRED while node stays
    # PROPOSAL until stage_deadline.
    advance_clock(anon_client, 1.001)
    expired_renew = auditor_client.post(
        f"{API_PREFIX}/leases/{lease_id}/renew",
        json_body={"claim_token": claim_token, "extend_sec": 60.0},
    )
    assert_error(expired_renew, 409, "LEASE_EXPIRED")

    mid_node = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}", auth=False
    ).json_dict()
    assert mid_node["effective_stage"] == "PROPOSAL"

    # Advance to 1s before stage_deadline -> node still PROPOSAL.
    t_mid = float(get_clock(anon_client)["now"])
    to_pre_stage = max(0.0, (stage_deadline - t_mid) - 1.0)
    advance_clock(anon_client, to_pre_stage)
    assert (
        proposer_client.get(f"{API_PREFIX}/nodes/{node_id}", auth=False).json_dict()[
            "effective_stage"
        ]
        == "PROPOSAL"
    )

    # Cross exact stage_deadline boundary -> node deterministically derives EXPIRED.
    advance_clock(anon_client, 1.001)
    final_node = proposer_client.get(
        f"{API_PREFIX}/nodes/{node_id}", auth=False
    ).json_dict()
    assert final_node["base_stage"] == "PROPOSAL"
    assert final_node["effective_stage"] == "EXPIRED"


def test_h6_cursor_pagination_survives_dispute_resolution_without_skipping(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """H6: Resolving page 1's dispute must not skip remaining disputes or 400."""
    direction = register_active_direction(admin_client)
    dir_id = str(direction["direction_id"])

    # Create 3 distinct ACCEPTED nodes and open 1 dispute on each (A, B, C).
    dispute_ids: list[str] = []
    for idx in range(3):
        node = create_accepted_node(
            dir_id,
            proposer_client=proposer_client,
            auditor_client=auditor_client,
            evidencer_client=evidencer_client,
            reviewer_client=reviewer_client,
            primary_score=0.70 + 0.05 * idx,
        )
        d_resp = disputer_client.post(
            f"{API_PREFIX}/nodes/{node['node_id']}/disputes",
            json_body={
                "target_tx_id": str(node["head_tx_id"]),
                "reason_code": f"H6_DISP_{idx}",
                "rationale": f"Dispute {idx} for H6 keyset pagination test.",
            },
        )
        assert d_resp.status == 201, d_resp.text()
        dispute_ids.append(str(d_resp.json_dict()["dispute_id"]))

    # 1. Fetch page 1 (limit=1) of BOTH unfiltered and status=OPEN dispute listings.
    unfiltered_p1 = anon_client.get(
        f"{API_PREFIX}/disputes",
        params={"direction_id": dir_id, "limit": 1},
        auth=False,
    )
    assert unfiltered_p1.status == 200, unfiltered_p1.text()
    u_body = unfiltered_p1.json_dict()
    first_id = str(u_body["items"][0]["dispute_id"])
    u_cursor = str(u_body["next_cursor"])

    open_p1 = anon_client.get(
        f"{API_PREFIX}/disputes",
        params={"direction_id": dir_id, "status": "OPEN", "limit": 1},
        auth=False,
    )
    assert open_p1.status == 200, open_p1.text()
    o_body = open_p1.json_dict()
    open_first_id = str(o_body["items"][0]["dispute_id"])
    o_cursor = str(o_body["next_cursor"])
    assert open_first_id == first_id

    # 2. Resolve the first dispute (mutating its status OPEN -> DISMISSED).
    d_lease = claim_lease_ok(
        arbiter_client,
        "DISPUTE_REVIEW",
        direction_ids=[dir_id],
        worker_id="h6-arbiter",
    )
    # Walk claims if scheduler returned a different dispute first; release others.
    held_to_release: list[dict[str, object]] = []
    while str(d_lease["dispute_id"]) != first_id:
        held_to_release.append(d_lease)
        d_lease = claim_lease_ok(
            arbiter_client,
            "DISPUTE_REVIEW",
            direction_ids=[dir_id],
            worker_id=f"h6-arbiter-{len(held_to_release)}",
        )
    dismiss = arbiter_client.post(
        f"{API_PREFIX}/leases/{d_lease['lease_id']}/submit",
        json_body={
            "claim_token": d_lease["claim_token"],
            "verdict": "DISMISS",
            "dismissal_kind": "GOOD_FAITH",
            "reason_code": "H6_DISMISSED",
            "adjudication_receipt": {"note": "Resolve page 1 dispute"},
        },
        idem_key=idempotency_key("h6-dismiss"),
    )
    assert dismiss.status == 200, dismiss.text()
    for other in held_to_release:
        arbiter_client.post(
            f"{API_PREFIX}/leases/{other['lease_id']}/release",
            json_body={"claim_token": other["claim_token"], "reason": "cleanup"},
        )

    expected_remaining = set(dispute_ids) - {first_id}

    # 3. Continuing unfiltered pagination from u_cursor MUST yield the remaining 2.
    seen_unfiltered: list[str] = []
    cur: str | None = u_cursor
    while cur is not None:
        nxt = anon_client.get(
            f"{API_PREFIX}/disputes",
            params={"direction_id": dir_id, "limit": 1, "cursor": cur},
            auth=False,
        )
        assert nxt.status == 200, nxt.text()
        body = nxt.json_dict()
        seen_unfiltered.extend(str(item["dispute_id"]) for item in body["items"])
        cur = body["next_cursor"]
    assert expected_remaining.issubset(set(seen_unfiltered)), (
        f"Unfiltered pagination skipped disputes after resolving {first_id}: "
        f"expected {expected_remaining}, got {seen_unfiltered}"
    )

    # 4. Continuing status=OPEN pagination from o_cursor MUST NOT 400 and MUST yield
    #    both remaining OPEN disputes!
    seen_open: list[str] = []
    cur = o_cursor
    while cur is not None:
        nxt = anon_client.get(
            f"{API_PREFIX}/disputes",
            params={
                "direction_id": dir_id,
                "status": "OPEN",
                "limit": 1,
                "cursor": cur,
            },
            auth=False,
        )
        assert nxt.status == 200, nxt.text()
        body = nxt.json_dict()
        seen_open.extend(str(item["dispute_id"]) for item in body["items"])
        cur = body["next_cursor"]
    assert set(seen_open) == expected_remaining, (
        f"Filtered status=OPEN pagination skipped disputes: "
        f"expected {expected_remaining}, got {seen_open}"
    )
