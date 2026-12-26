"""HTTP black-box conformance tests for Graph Topology, Frontier, and ExternalRefs.

Covers Stage 3 (`NOVEL`/`EXPLOIT`/`COMBINED` invariants, Direction Isolation,
Layer B non-tainting `REVISES` & cross-direction `PORTED_FROM`, `ACCEPTED`-only
`SUPPORTS`/`CONTRADICTS` lifecycle coupling across undo/redo, domain-blind
`ExternalRef` canonicalization, and `indexed_metrics` RFC 6901 JSON Pointer
frontier sorting + Item 17 multi-evidencer metric aggregation) and Stage 5.2
graph/lineage/subgraph/events/edges endpoints.

Zero imports from `src/avgrs` are permitted.
"""

from __future__ import annotations

import json

import pytest

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    advance_node_to_accepted,
    advance_node_to_evidenced,
    advance_node_to_verified,
    assert_error,
    claim_lease_ok,
    create_accepted_node,
    idempotency_key,
    make_artifact_ref,
    make_direction_payload,
    register_active_direction,
    submit_proposal,
    unique_id,
    upload_blob,
)


def _get_node(client: ApiClient, node_id: str) -> dict[str, object]:
    resp = client.get(f"{API_PREFIX}/nodes/{node_id}", auth=False)
    assert resp.status == 200, f"GET /nodes/{node_id} failed: {resp.text()}"
    return resp.json_dict()


def _open_and_uphold_rollback(
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    direction_id: str,
    node_id: str,
    target_tx_id: str,
    *,
    reason_code: str = "ROLLBACK",
) -> str:
    open_resp = disputer_client.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": target_tx_id,
            "reason_code": reason_code,
            "rationale": "Testing lifecycle coupling.",
        },
    )
    assert open_resp.status == 201, open_resp.text()
    lease = claim_lease_ok(
        arbiter_client, "DISPUTE_REVIEW", direction_ids=[direction_id]
    )
    sub_resp = arbiter_client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "verdict": "UPHOLD_ROLLBACK",
            "reason_code": reason_code,
            "adjudication_receipt": {"ok": True},
        },
        idem_key=idempotency_key("graph-rb"),
    )
    assert sub_resp.status == 200, sub_resp.text()
    return str(sub_resp.json_dict()["tx_ids"][0])


# ---------------------------------------------------------------------------
# 1. NOVEL / EXPLOIT / COMBINED invariants & Direction Isolation
# ---------------------------------------------------------------------------


def test_lineage_kind_arity_parent_preconditions_and_direction_isolation(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
) -> None:
    """Enforce NOVEL/EXPLOIT/COMBINED arity, ACCEPTED pin, and Direction Isolation."""
    dir_a = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_b = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_a_id = str(dir_a["direction_id"])
    dir_b_id = str(dir_b["direction_id"])

    # Create two ACCEPTED nodes and one VERIFIED (non-accepted) node in Dir A.
    a1 = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    a2 = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    a1_id, a1_acc_tx = str(a1["node_id"]), str(a1["head_tx_id"])
    a2_id, a2_acc_tx = str(a2["node_id"]), str(a2["head_tx_id"])
    a1_ver_tx = str(a1["active_chain"][1]["tx_id"])

    a_ver_only = submit_proposal(proposer_client, dir_a_id)
    a_ver_id = str(a_ver_only["node_id"])
    _, ver_sub = advance_node_to_verified(dir_a_id, auditor_client=auditor_client)
    a_ver_only_tx = str(ver_sub["tx_ids"][0])

    # Create one ACCEPTED node in Dir B.
    b1 = create_accepted_node(
        dir_b_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    b1_id, b1_acc_tx = str(b1["node_id"]), str(b1["head_tx_id"])

    bundle_meta = upload_blob(
        proposer_client, b"lineage-test-bundle", media_type="application/octet-stream"
    )
    bundle_ref = [make_artifact_ref("candidate_bundle", bundle_meta)]

    def _post_node(
        direction_id: str,
        lineage_kind: str,
        parents: list[dict[str, str]],
    ):
        return proposer_client.post(
            f"{API_PREFIX}/directions/{direction_id}/nodes",
            json_body={
                "lineage_kind": lineage_kind,
                "parents": parents,
                "payload": {"claim": f"test-{lineage_kind}"},
                "input_artifacts": bundle_ref,
            },
        )

    # NOVEL requires 0 parents.
    assert_error(
        _post_node(
            dir_a_id, "NOVEL", [{"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx}]
        ),
        400,
        "INVALID_LINEAGE",
    )

    # EXPLOIT requires exactly 1 parent.
    assert_error(_post_node(dir_a_id, "EXPLOIT", []), 400, "INVALID_LINEAGE")
    assert_error(
        _post_node(
            dir_a_id,
            "EXPLOIT",
            [
                {"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx},
                {"parent_node_id": a2_id, "parent_tx_id": a2_acc_tx},
            ],
        ),
        400,
        "INVALID_LINEAGE",
    )

    # COMBINED requires 2 DISTINCT parents.
    assert_error(_post_node(dir_a_id, "COMBINED", []), 400, "INVALID_LINEAGE")
    assert_error(
        _post_node(
            dir_a_id,
            "COMBINED",
            [{"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx}],
        ),
        400,
        "INVALID_LINEAGE",
    )
    assert_error(
        _post_node(
            dir_a_id,
            "COMBINED",
            [
                {"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx},
                {"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx},
            ],
        ),
        400,
        "INVALID_LINEAGE",
    )

    # Non-ACCEPTED parent or non-ACCEPTED tx_id -> 409 PARENT_NOT_ACCEPTED.
    assert_error(
        _post_node(
            dir_a_id,
            "EXPLOIT",
            [{"parent_node_id": a_ver_id, "parent_tx_id": a_ver_only_tx}],
        ),
        409,
        "PARENT_NOT_ACCEPTED",
    )
    assert_error(
        _post_node(
            dir_a_id,
            "EXPLOIT",
            [{"parent_node_id": a1_id, "parent_tx_id": a1_ver_tx}],
        ),
        409,
        "PARENT_NOT_ACCEPTED",
    )

    # Direction Isolation: structural parents MUST belong to the same Direction.
    assert_error(
        _post_node(
            dir_b_id,
            "EXPLOIT",
            [{"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx}],
        ),
        400,
        "INVALID_LINEAGE",
    )
    assert_error(
        _post_node(
            dir_b_id,
            "COMBINED",
            [
                {"parent_node_id": b1_id, "parent_tx_id": b1_acc_tx},
                {"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx},
            ],
        ),
        400,
        "INVALID_LINEAGE",
    )

    # Valid EXPLOIT and valid COMBINED succeed in-direction.
    ok_exploit = _post_node(
        dir_a_id,
        "EXPLOIT",
        [{"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx}],
    )
    assert ok_exploit.status == 201, ok_exploit.text()
    assert ok_exploit.json_dict()["lineage_kind"] == "EXPLOIT"

    ok_combined = _post_node(
        dir_a_id,
        "COMBINED",
        [
            {"parent_node_id": a1_id, "parent_tx_id": a1_acc_tx},
            {"parent_node_id": a2_id, "parent_tx_id": a2_acc_tx},
        ],
    )
    assert ok_combined.status == 201, ok_combined.text()
    assert ok_combined.json_dict()["lineage_kind"] == "COMBINED"
    assert len(ok_combined.json_dict()["parents"]) == 2


# ---------------------------------------------------------------------------
# 2. Frontier sorting via Direction-declared indexed_metrics JSON Pointers
# ---------------------------------------------------------------------------


def test_frontier_indexed_metrics_json_pointer_sorting_and_empty_metrics(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
) -> None:
    """Frontier extracts RFC 6901 JSON Pointers, sorts asc/desc, filters ACCEPTED."""
    direction = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        indexed_metrics={
            "primary_score": {"pointer": "/metrics/primary_score", "order": "desc"},
            "latency_ms": {"pointer": "/metrics/latency_ms", "order": "asc"},
        },
    )
    dir_id = str(direction["direction_id"])

    def _accept_with_metrics(score: float, latency: float) -> str:
        node = submit_proposal(proposer_client, dir_id)
        nid = str(node["node_id"])
        advance_node_to_verified(dir_id, auditor_client=auditor_client)
        advance_node_to_evidenced(
            dir_id,
            evidencer_client=evidencer_client,
            evidence_payload={
                "metrics": {"primary_score": score, "latency_ms": latency},
                "status": "OK",
                "failure_reason": None,
            },
        )
        advance_node_to_accepted(dir_id, reviewer_client=reviewer_client)
        return nid

    n_mid = _accept_with_metrics(0.80, 12.5)
    n_high = _accept_with_metrics(0.95, 45.0)
    n_low = _accept_with_metrics(0.60, 5.0)

    # Add a REJECTED node and an active VERIFIED node (both excluded from frontier).
    rej = submit_proposal(proposer_client, dir_id)
    advance_node_to_verified(
        dir_id,
        auditor_client=auditor_client,
        verdict="FAIL",
        reason_code="BAD_HYPOTHESIS",
    )
    ver_only = submit_proposal(proposer_client, dir_id)
    advance_node_to_verified(dir_id, auditor_client=auditor_client)

    # Sort by primary_score (default desc from indexed_metrics spec).
    resp_desc = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        params={"sort_by": "primary_score"},
        auth=False,
    )
    assert resp_desc.status == 200, resp_desc.text()
    items_desc = resp_desc.json_dict()["items"]
    assert [n["node_id"] for n in items_desc] == [n_high, n_mid, n_low]
    assert items_desc[0]["metrics"]["primary_score"] == pytest.approx(0.95)
    assert items_desc[0]["metrics"]["latency_ms"] == pytest.approx(45.0)
    assert str(rej["node_id"]) not in {n["node_id"] for n in items_desc}
    assert str(ver_only["node_id"]) not in {n["node_id"] for n in items_desc}

    # Explicit order=asc overrides Direction default desc.
    resp_asc = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        params={"sort_by": "primary_score", "order": "asc"},
        auth=False,
    )
    assert resp_asc.status == 200, resp_asc.text()
    assert [n["node_id"] for n in resp_asc.json_dict()["items"]] == [
        n_low,
        n_mid,
        n_high,
    ]

    # Sort by latency_ms (default asc from indexed_metrics spec).
    resp_lat = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        params={"sort_by": "latency_ms"},
        auth=False,
    )
    assert resp_lat.status == 200, resp_lat.text()
    assert [n["node_id"] for n in resp_lat.json_dict()["items"]] == [
        n_low,
        n_mid,
        n_high,
    ]

    # Unknown sort_by key -> 400 SCHEMA_VALIDATION_FAILED.
    bad_sort = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_id}/frontier",
        params={"sort_by": "nonexistent_metric"},
        auth=False,
    )
    assert_error(bad_sort, 400, "SCHEMA_VALIDATION_FAILED")

    # Domain with indexed_metrics={} (e.g., Lean 4 proofs) serves frontier cleanly.
    proof_dir = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        runner_type="avgrs.official/lean4-lake-v1",
        indexed_metrics={},
    )
    proof_dir_id = str(proof_dir["direction_id"])
    proof_node = create_accepted_node(
        proof_dir_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    proof_frontier = proposer_client.get(
        f"{API_PREFIX}/directions/{proof_dir_id}/frontier", auth=False
    )
    assert proof_frontier.status == 200, proof_frontier.text()
    pf_items = proof_frontier.json_dict()["items"]
    assert len(pf_items) == 1
    assert pf_items[0]["node_id"] == proof_node["node_id"]
    assert pf_items[0]["metrics"] == {}


# ---------------------------------------------------------------------------
# 3. Direction graph export, raw NodeEvent log, Lineage & Subgraph queries
# ---------------------------------------------------------------------------


def test_direction_graph_export_events_lineage_and_subgraph(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """Verify /graph, /events, /lineage (ancestors/descendants/both), and /subgraph."""
    dir_a = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
    )
    dir_b = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_a_id = str(dir_a["direction_id"])
    dir_b_id = str(dir_b["direction_id"])

    # Topology matching AVGRS-Graph-Topology.mmd:
    # A1 (NOVEL, ACCEPTED) -> A2 (EXPLOIT, ACCEPTED), A3 (EXPLOIT, REJECTED),
    # A4 (EXPLOIT, ACCEPTED, REVISES A3), A5 (COMBINED of A2+A4, ACCEPTED).
    a1 = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        primary_score=0.50,
    )
    a1_id, a1_tx = str(a1["node_id"]), str(a1["head_tx_id"])

    a2 = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a1_id, "parent_tx_id": a1_tx}],
        primary_score=0.70,
    )
    a2_id, a2_tx = str(a2["node_id"]), str(a2["head_tx_id"])

    a3 = submit_proposal(
        proposer_client,
        dir_a_id,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a1_id, "parent_tx_id": a1_tx}],
    )
    a3_id = str(a3["node_id"])
    advance_node_to_verified(
        dir_a_id, auditor_client=auditor_client, verdict="FAIL", reason_code="FAIL_A3"
    )

    a4 = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        lineage_kind="EXPLOIT",
        parents=[{"parent_node_id": a1_id, "parent_tx_id": a1_tx}],
        informational_edges=[{"target_node_id": a3_id, "relation": "REVISES"}],
        primary_score=0.80,
    )
    a4_id, a4_tx = str(a4["node_id"]), str(a4["head_tx_id"])

    a5 = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        lineage_kind="COMBINED",
        parents=[
            {"parent_node_id": a2_id, "parent_tx_id": a2_tx},
            {"parent_node_id": a4_id, "parent_tx_id": a4_tx},
        ],
        primary_score=0.95,
    )
    a5_id = str(a5["node_id"])

    # Cross-direction node B1 PORTED_FROM A2.
    b1 = create_accepted_node(
        dir_b_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        lineage_kind="NOVEL",
        informational_edges=[{"target_node_id": a2_id, "relation": "PORTED_FROM"}],
    )
    b1_id = str(b1["node_id"])

    # --- GET /directions/{id}/graph ---
    graph_resp = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_a_id}/graph", auth=False
    )
    assert graph_resp.status == 200, graph_resp.text()
    graph = graph_resp.json_dict()
    assert graph["direction_id"] == dir_a_id
    assert isinstance(graph["generated_at"], (int, float))
    assert {n["node_id"] for n in graph["nodes"]} == {a1_id, a2_id, a3_id, a4_id, a5_id}
    # Compact GraphNodeSummary must not embed raw payload or artifact blobs.
    for gnode in graph["nodes"]:
        assert "payload" not in gnode
        assert "input_artifacts" not in gnode

    struct_pairs = {
        (e["parent_node_id"], e["child_node_id"]) for e in graph["structural_edges"]
    }
    assert struct_pairs == {
        (a1_id, a2_id),
        (a1_id, a3_id),
        (a1_id, a4_id),
        (a2_id, a5_id),
        (a4_id, a5_id),
    }
    assert all(e["pin_valid"] is True for e in graph["structural_edges"])
    assert any(
        e["source_node_id"] == a4_id
        and e["target_node_id"] == a3_id
        and e["relation"] == "REVISES"
        for e in graph["informational_edges"]
    )

    graph_no_info = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_a_id}/graph",
        params={"include_informational": False},
        auth=False,
    ).json_dict()
    assert graph_no_info["informational_edges"] == []

    # --- GET /nodes/{id}/events ---
    ev_resp = proposer_client.get(f"{API_PREFIX}/nodes/{a5_id}/events", auth=False)
    assert ev_resp.status == 200, ev_resp.text()
    ev_data = ev_resp.json_dict()
    assert ev_data["node_id"] == a5_id
    assert ev_data["direction_id"] == dir_a_id
    events = ev_data["events"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert [e["kind"] for e in events] == [
        "NODE_CREATED",
        "STAGE_ADVANCED",
        "STAGE_ADVANCED",
        "STAGE_ADVANCED",
    ]
    assert events[0]["lineage_kind"] == "COMBINED"
    assert len(events[0]["payload_hash"]) == 64
    for i in range(1, len(events)):
        assert events[i]["timestamp"] >= events[i - 1]["timestamp"]

    # --- GET /nodes/{id}/lineage?direction=ancestors|descendants|both&depth=... ---
    anc_d1 = proposer_client.get(
        f"{API_PREFIX}/nodes/{a5_id}/lineage",
        params={"direction": "ancestors", "depth": 1},
        auth=False,
    ).json_dict()
    assert {n["node_id"] for n in anc_d1["nodes"]} == {a5_id, a2_id, a4_id}

    anc_d2 = proposer_client.get(
        f"{API_PREFIX}/nodes/{a5_id}/lineage",
        params={"direction": "ancestors", "depth": 2},
        auth=False,
    ).json_dict()
    assert {n["node_id"] for n in anc_d2["nodes"]} == {a5_id, a2_id, a4_id, a1_id}

    desc_d1 = proposer_client.get(
        f"{API_PREFIX}/nodes/{a1_id}/lineage",
        params={"direction": "descendants", "depth": 1},
        auth=False,
    ).json_dict()
    assert {n["node_id"] for n in desc_d1["nodes"]} == {a1_id, a2_id, a3_id, a4_id}

    both_d1 = proposer_client.get(
        f"{API_PREFIX}/nodes/{a4_id}/lineage",
        params={"direction": "both", "depth": 1, "include_informational": False},
        auth=False,
    ).json_dict()
    assert {n["node_id"] for n in both_d1["nodes"]} == {a1_id, a4_id, a5_id}
    assert both_d1["informational_edges"] == []

    both_d1_info = proposer_client.get(
        f"{API_PREFIX}/nodes/{a4_id}/lineage",
        params={"direction": "both", "depth": 1, "include_informational": True},
        auth=False,
    ).json_dict()
    assert a3_id in {n["node_id"] for n in both_d1_info["nodes"]}
    assert any(e["relation"] == "REVISES" for e in both_d1_info["informational_edges"])

    depth0 = proposer_client.get(
        f"{API_PREFIX}/nodes/{a2_id}/lineage",
        params={"direction": "both", "depth": 0},
        auth=False,
    ).json_dict()
    assert {n["node_id"] for n in depth0["nodes"]} == {a2_id}

    # --- POST /graph/subgraph (multi-seed, cross-direction toggle) ---
    sub_local = proposer_client.post(
        f"{API_PREFIX}/graph/subgraph",
        json_body={
            "seed_node_ids": [a2_id, a4_id],
            "depth": 1,
            "include_informational": True,
            "include_cross_direction": False,
        },
        auth=False,
    )
    assert sub_local.status == 200, sub_local.text()
    sub_local_ids = {n["node_id"] for n in sub_local.json_dict()["nodes"]}
    assert {a1_id, a2_id, a3_id, a4_id, a5_id}.issubset(sub_local_ids)
    assert b1_id not in sub_local_ids

    sub_cross = proposer_client.post(
        f"{API_PREFIX}/graph/subgraph",
        json_body={
            "seed_node_ids": [a2_id],
            "depth": 1,
            "include_informational": True,
            "include_cross_direction": True,
        },
        auth=False,
    )
    assert sub_cross.status == 200, sub_cross.text()
    sub_cross_data = sub_cross.json_dict()
    assert b1_id in {n["node_id"] for n in sub_cross_data["nodes"]}
    assert any(
        e["source_node_id"] == b1_id
        and e["target_node_id"] == a2_id
        and e["relation"] == "PORTED_FROM"
        for e in sub_cross_data["informational_edges"]
    )

    # Invalid subgraph requests: empty seeds (400) and unknown seed (404).
    assert_error(
        proposer_client.post(
            f"{API_PREFIX}/graph/subgraph",
            json_body={"seed_node_ids": []},
            auth=False,
        ),
        400,
        "SCHEMA_VALIDATION_FAILED",
    )
    assert_error(
        proposer_client.post(
            f"{API_PREFIX}/graph/subgraph",
            json_body={"seed_node_ids": [unique_id("missing-node")]},
            auth=False,
        ),
        404,
        "NOT_FOUND",
    )

    # Voiding A2's ACCEPTED tx marks edge A2->A5 as pin_valid=False in /graph.
    _open_and_uphold_rollback(disputer_client, arbiter_client, dir_a_id, a2_id, a2_tx)
    graph_after_void = proposer_client.get(
        f"{API_PREFIX}/directions/{dir_a_id}/graph", auth=False
    ).json_dict()
    a2_a5_edge = next(
        e
        for e in graph_after_void["structural_edges"]
        if e["parent_node_id"] == a2_id and e["child_node_id"] == a5_id
    )
    assert a2_a5_edge["pin_valid"] is False


# ---------------------------------------------------------------------------
# 4. REVISES, cross-direction non-tainting PORTED_FROM & SUPPORTS/CONTRADICTS
# ---------------------------------------------------------------------------


def test_revises_and_cross_direction_non_tainting_ported_from(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
    anon_client: ApiClient,
) -> None:
    """REVISES stays in-direction; PORTED_FROM is cross-direction & non-tainting."""
    dir_a = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
        stage_ttls={
            "proposal_sec": 60.0,
            "verified_sec": 3600.0,
            "evidenced_sec": 3600.0,
        },
    )
    dir_b = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        appeal_cooldown_sec=0.0,
    )
    dir_a_id = str(dir_a["direction_id"])
    dir_b_id = str(dir_b["direction_id"])

    # Create an EXPIRED node in Dir A, then REVISES it with a fresh PROPOSAL in Dir A.
    exp_node = submit_proposal(proposer_client, dir_a_id)
    exp_id = str(exp_node["node_id"])
    advance_clock(anon_client, 65.0)
    assert _get_node(proposer_client, exp_id)["effective_stage"] == "EXPIRED"

    revised = submit_proposal(
        proposer_client,
        dir_a_id,
        informational_edges=[{"target_node_id": exp_id, "relation": "REVISES"}],
    )
    assert any(
        e["target_node_id"] == exp_id and e["relation"] == "REVISES"
        for e in revised["informational_edges"]
    )

    # Cross-direction REVISES is forbidden (400 INVALID_LINEAGE).
    bundle_meta = upload_blob(
        proposer_client, b"info-edge-bundle", media_type="application/octet-stream"
    )
    bundle_ref = [make_artifact_ref("candidate_bundle", bundle_meta)]
    cross_revises = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_b_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "cross-dir revises"},
            "input_artifacts": bundle_ref,
            "informational_edges": [{"target_node_id": exp_id, "relation": "REVISES"}],
        },
    )
    assert_error(cross_revises, 400, "INVALID_LINEAGE")

    # Accept A_src in Dir A and port it into Dir B via PORTED_FROM.
    a_src = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    a_src_id = str(a_src["node_id"])
    a_src_tx = str(a_src["head_tx_id"])

    # Same-direction PORTED_FROM is rejected (must be cross-direction).
    same_dir_port = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_a_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "same-dir port"},
            "input_artifacts": bundle_ref,
            "informational_edges": [
                {"target_node_id": a_src_id, "relation": "PORTED_FROM"}
            ],
        },
    )
    assert_error(same_dir_port, 400, "INVALID_LINEAGE")

    # PORTED_FROM targeting non-ACCEPTED node (exp_id) is rejected.
    unaccepted_port = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_b_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "port non-accepted"},
            "input_artifacts": bundle_ref,
            "informational_edges": [
                {"target_node_id": exp_id, "relation": "PORTED_FROM"}
            ],
        },
    )
    assert_error(unaccepted_port, (400, 409), "INVALID_LINEAGE")

    # Valid cross-direction PORTED_FROM: B_port independently re-verified & ACCEPTED.
    b_port = create_accepted_node(
        dir_b_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        informational_edges=[
            {
                "target_node_id": a_src_id,
                "relation": "PORTED_FROM",
                "target_tx_id": a_src_tx,
            }
        ],
    )
    b_port_id = str(b_port["node_id"])

    # Undo A_src's ACCEPTED tx in Dir A -> B_port in Dir B MUST STAY UNTAINTED!
    _open_and_uphold_rollback(
        disputer_client, arbiter_client, dir_a_id, a_src_id, a_src_tx
    )
    assert _get_node(proposer_client, a_src_id)["effective_stage"] == "EVIDENCED"
    b_port_after = _get_node(proposer_client, b_port_id)
    assert b_port_after["effective_stage"] == "ACCEPTED"
    assert b_port_after["tainted"] is False
    assert b_port_after["taint_report"] == {"tainted": False, "broken_pins": []}


def test_supports_contradicts_accepted_only_and_void_redo_activation(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    reviewer_client: ApiClient,
    disputer_client: ApiClient,
    arbiter_client: ApiClient,
) -> None:
    """SUPPORTS/CONTRADICTS are ACCEPTED-only; void deactivates and redo reactivates."""
    dir_a = register_active_direction(
        admin_client, proposer_client=proposer_client, appeal_cooldown_sec=0.0
    )
    dir_b = register_active_direction(
        admin_client, proposer_client=proposer_client, appeal_cooldown_sec=0.0
    )
    dir_a_id = str(dir_a["direction_id"])
    dir_b_id = str(dir_b["direction_id"])

    target_a = create_accepted_node(
        dir_a_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    target_a_id = str(target_a["node_id"])

    # Proposal-time SUPPORTS/CONTRADICTS must be rejected.
    bundle_meta = upload_blob(
        proposer_client, b"claim-bundle", media_type="application/octet-stream"
    )
    bad_prop = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_b_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "premature supports"},
            "input_artifacts": [make_artifact_ref("candidate_bundle", bundle_meta)],
            "informational_edges": [
                {"target_node_id": target_a_id, "relation": "SUPPORTS"}
            ],
        },
    )
    assert_error(bad_prop, 400, "SCHEMA_VALIDATION_FAILED")

    # Acceptance FAIL cannot emit SUPPORTS or CONTRADICTS (REJECTED != refutation).
    fail_node = submit_proposal(proposer_client, dir_b_id)
    advance_node_to_verified(dir_b_id, auditor_client=auditor_client)
    advance_node_to_evidenced(dir_b_id, evidencer_client=evidencer_client)
    fail_lease = claim_lease_ok(
        reviewer_client, "ACCEPTANCE_REVIEW", direction_ids=[dir_b_id]
    )
    bad_fail_edge = reviewer_client.post(
        f"{API_PREFIX}/leases/{fail_lease['lease_id']}/submit",
        json_body={
            "claim_token": fail_lease["claim_token"],
            "verdict": "FAIL",
            "reason_code": "WEAK_RESULT",
            "rejection_scope": "EMPIRICAL_FAILURE",
            "review_receipt": {"ok": False},
            "informational_edges": [
                {"target_node_id": target_a_id, "relation": "CONTRADICTS"}
            ],
        },
        idem_key=idempotency_key("fail-contradicts"),
    )
    assert bad_fail_edge.status in (400, 409), bad_fail_edge.text()
    err_code = bad_fail_edge.error_code()
    assert err_code in (
        "SCHEMA_VALIDATION_FAILED",
        "INVALID_TRANSITION",
        "INVALID_LINEAGE",
    )
    # Cleanly reject that node without informational edges so queue is clear.
    clean_fail = reviewer_client.post(
        f"{API_PREFIX}/leases/{fail_lease['lease_id']}/submit",
        json_body={
            "claim_token": fail_lease["claim_token"],
            "verdict": "FAIL",
            "reason_code": "WEAK_RESULT",
            "rejection_scope": "EMPIRICAL_FAILURE",
            "review_receipt": {"ok": False},
            "informational_edges": [],
        },
        idem_key=idempotency_key("fail-clean"),
    )
    assert clean_fail.status == 200, clean_fail.text()
    assert (
        _get_node(proposer_client, str(fail_node["node_id"]))["effective_stage"]
        == "REJECTED"
    )

    # Valid ACCEPTED node in Dir B emits cross-direction SUPPORTS + CONTRADICTS.
    target_b = create_accepted_node(
        dir_b_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
    )
    target_b_id = str(target_b["node_id"])

    claim_node = create_accepted_node(
        dir_b_id,
        proposer_client=proposer_client,
        auditor_client=auditor_client,
        evidencer_client=evidencer_client,
        reviewer_client=reviewer_client,
        acceptance_edges=[
            {"target_node_id": target_a_id, "relation": "SUPPORTS"},
            {"target_node_id": target_b_id, "relation": "CONTRADICTS"},
        ],
    )
    claim_id = str(claim_node["node_id"])
    claim_acc_tx = str(claim_node["head_tx_id"])

    # GET /edges filters by relation, direction_id, source_node_id, target_node_id.
    sup_edges = proposer_client.get(
        f"{API_PREFIX}/edges",
        params={"relation": "SUPPORTS", "source_node_id": claim_id},
        auth=False,
    ).json_dict()["items"]
    assert len(sup_edges) == 1
    assert sup_edges[0]["target_node_id"] == target_a_id
    assert sup_edges[0]["source_tx_id"] == claim_acc_tx
    assert sup_edges[0]["active"] is True

    con_edges = proposer_client.get(
        f"{API_PREFIX}/edges",
        params={
            "relation": "CONTRADICTS",
            "direction_id": dir_b_id,
            "target_node_id": target_b_id,
        },
        auth=False,
    ).json_dict()["items"]
    assert len(con_edges) == 1
    assert con_edges[0]["source_node_id"] == claim_id
    assert con_edges[0]["active"] is True

    # Void claim_node's ACCEPTED tx -> SUPPORTS & CONTRADICTS auto-deactivate!
    void_tx = _open_and_uphold_rollback(
        disputer_client, arbiter_client, dir_b_id, claim_id, claim_acc_tx
    )
    active_after_void = proposer_client.get(
        f"{API_PREFIX}/edges",
        params={"source_node_id": claim_id},
        auth=False,
    ).json_dict()["items"]
    assert active_after_void == []

    all_after_void = proposer_client.get(
        f"{API_PREFIX}/edges",
        params={"source_node_id": claim_id, "include_inactive": True},
        auth=False,
    ).json_dict()["items"]
    assert len(all_after_void) == 2
    assert all(e["active"] is False for e in all_after_void)

    # Redo void_tx -> SUPPORTS & CONTRADICTS automatically reactivate!
    _open_and_uphold_rollback(
        disputer_client, arbiter_client, dir_b_id, claim_id, void_tx, reason_code="REDO"
    )
    reactivated = proposer_client.get(
        f"{API_PREFIX}/edges",
        params={"source_node_id": claim_id},
        auth=False,
    ).json_dict()["items"]
    assert len(reactivated) == 2
    assert {e["relation"] for e in reactivated} == {"SUPPORTS", "CONTRADICTS"}
    assert all(e["active"] is True for e in reactivated)


# ---------------------------------------------------------------------------
# 5. Canonical ExternalRef cross-Direction lookup & validation
# ---------------------------------------------------------------------------


def test_external_refs_canonicalization_cross_direction_lookup_and_rejection(
    admin_client: ApiClient,
    proposer_client: ApiClient,
) -> None:
    """ExternalRefs canonicalize arXiv/DOI/URL across Directions and reject bad URIs."""
    dir_a = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_b = register_active_direction(admin_client, proposer_client=proposer_client)
    dir_a_id = str(dir_a["direction_id"])
    dir_b_id = str(dir_b["direction_id"])

    # Use unique suffix numbers so parallel/repeat runs never collide on global refs.
    unique_suffix = str(int(unique_id("ref")[-6:], 16) % 90000 + 10000)
    arxiv_id = f"2401.{unique_suffix}"
    doi_suffix = f"10.1038/avgrs-{unique_suffix}"
    clean_url = f"https://example.org/papers/{unique_suffix}"

    # Cite via different equivalent raw forms across two separate Directions.
    node_a = submit_proposal(
        proposer_client,
        dir_a_id,
        external_refs=[
            f"https://arxiv.org/abs/{arxiv_id}",
            f"https://doi.org/{doi_suffix.upper()}",
            f"{clean_url}/?utm_source=twitter&b=2&a=1#section-3",
        ],
    )
    node_b = submit_proposal(
        proposer_client,
        dir_b_id,
        external_refs=[
            f"http://arxiv.org/pdf/{arxiv_id}.pdf",
            f"DOI:{doi_suffix}.",
            f"{clean_url}?a=1&b=2&utm_medium=email",
        ],
    )
    a_id, b_id = str(node_a["node_id"]), str(node_b["node_id"])

    # Canonical forms stored on node detail.
    assert f"arxiv:{arxiv_id}" in node_a["external_refs"]
    assert f"doi:{doi_suffix}" in node_a["external_refs"]

    # Cross-Direction lookup via arXiv canonical or URL form returns BOTH nodes.
    arxiv_lookup = proposer_client.get(
        f"{API_PREFIX}/external-refs",
        params={"uri": f"arXiv:{arxiv_id}"},
        auth=False,
    )
    assert arxiv_lookup.status == 200, arxiv_lookup.text()
    arxiv_data = arxiv_lookup.json_dict()
    assert arxiv_data["canonical_uri"] == f"arxiv:{arxiv_id}"
    assert {h["node_id"] for h in arxiv_data["items"]} == {a_id, b_id}
    assert {h["direction_id"] for h in arxiv_data["items"]} == {dir_a_id, dir_b_id}

    # Lookup via DOI URL variant returns BOTH nodes under lowercase canonical doi:.
    doi_lookup = proposer_client.get(
        f"{API_PREFIX}/external-refs",
        params={"uri": f"http://dx.doi.org/{doi_suffix}"},
        auth=False,
    )
    assert doi_lookup.status == 200, doi_lookup.text()
    doi_data = doi_lookup.json_dict()
    assert doi_data["canonical_uri"] == f"doi:{doi_suffix}"
    assert {h["node_id"] for h in doi_data["items"]} == {a_id, b_id}

    # Lookup via normalized URL strips utm_* tracking params & fragment.
    url_lookup = proposer_client.get(
        f"{API_PREFIX}/external-refs",
        params={"uri": f"{clean_url}?a=1&b=2"},
        auth=False,
    )
    assert url_lookup.status == 200, url_lookup.text()
    assert {h["node_id"] for h in url_lookup.json_dict()["items"]} == {a_id, b_id}

    # Unsafe / malformed external_refs rejected with 400 INVALID_EXTERNAL_REF.
    for bad_uri in ("javascript:alert(1)", "not-a-uri", "file:///etc/passwd"):
        bad_query = proposer_client.get(
            f"{API_PREFIX}/external-refs",
            params={"uri": bad_uri},
            auth=False,
        )
        assert_error(bad_query, 400, "INVALID_EXTERNAL_REF")

    bundle_meta = upload_blob(
        proposer_client,
        json.dumps({"k": "v"}).encode("utf-8"),
        media_type="application/octet-stream",
    )
    bad_prop_ref = proposer_client.post(
        f"{API_PREFIX}/directions/{dir_a_id}/nodes",
        json_body={
            "lineage_kind": "NOVEL",
            "parents": [],
            "payload": {"claim": "bad ref"},
            "input_artifacts": [make_artifact_ref("candidate_bundle", bundle_meta)],
            "external_refs": ["javascript:alert(1)"],
        },
    )
    assert_error(bad_prop_ref, 400, "INVALID_EXTERNAL_REF")


# ---------------------------------------------------------------------------
# 6. Item 17: Multi-evidencer indexed_metrics aggregation & missing/null values
# ---------------------------------------------------------------------------


def test_item17_multi_evidencer_indexed_metrics_aggregation_and_missing_values(
    admin_client: ApiClient,
    proposer_client: ApiClient,
    auditor_client: ApiClient,
    evidencer_client: ApiClient,
    evidencer2_client: ApiClient,
    evidencer3_client: ApiClient,
    reviewer_client: ApiClient,
) -> None:
    """Multi-evidencer (k=3) indexed_metrics aggregates only present non-null
    numeric values (median/mean/min/max), never substitutes 0, and leaves
    all-missing/all-null metrics unindexed."""
    # Invalid aggregation mode is rejected at Direction registration time.
    bad_dir_payload = make_direction_payload(
        indexed_metrics={
            "accuracy": {
                "pointer": "/metrics/accuracy",
                "order": "desc",
                "aggregation": "sum",
            }
        }
    )
    bad_dir_resp = proposer_client.post(
        f"{API_PREFIX}/directions", json_body=bad_dir_payload
    )
    assert_error(bad_dir_resp, 400, "SCHEMA_VALIDATION_FAILED")

    # Part A: Exact Item 17 median scenario (k=3):
    # accuracy: [0.91, 0.89, 0.93] -> 0.91
    # tier_3:   [0.75, missing, 0.81] -> even-count median = (0.75 + 0.81) / 2 = 0.78
    # tier_4:   [missing, null, missing] -> unindexed (never 0)
    median_dir = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        required_evidence_count=3,
        max_concurrent_leases=3,
        evidence_schema={
            "type": "object",
            "required": ["metrics", "status"],
            "properties": {
                "metrics": {
                    "type": "object",
                    "required": ["accuracy"],
                    "properties": {
                        "accuracy": {"type": "number"},
                        "tier_3": {"type": ["number", "null"]},
                        "tier_4": {"type": ["number", "null"]},
                    },
                    "additionalProperties": True,
                },
                "status": {"type": "string"},
            },
            "additionalProperties": True,
        },
        indexed_metrics={
            "accuracy": {
                "pointer": "/metrics/accuracy",
                "order": "desc",
                "aggregation": "median",
            },
            "tier_3": {
                "pointer": "/metrics/tier_3",
                "order": "desc",
                "aggregation": "median",
            },
            "tier_4": {
                "pointer": "/metrics/tier_4",
                "order": "desc",
                "aggregation": "median",
            },
        },
    )
    median_dir_id = str(median_dir["direction_id"])

    node_m = submit_proposal(proposer_client, median_dir_id)
    node_m_id = str(node_m["node_id"])
    advance_node_to_verified(median_dir_id, auditor_client=auditor_client)

    _, m_r1 = advance_node_to_evidenced(
        median_dir_id,
        evidencer_client=evidencer_client,
        evidence_payload={
            "metrics": {"accuracy": 0.91, "tier_3": 0.75},
            "status": "OK",
        },
        worker_id="item17-e1",
    )
    assert m_r1["gate_outcome"] == "PENDING"

    _, m_r2 = advance_node_to_evidenced(
        median_dir_id,
        evidencer_client=evidencer2_client,
        evidence_payload={
            "metrics": {"accuracy": 0.89, "tier_4": None},
            "status": "OK",
        },
        worker_id="item17-e2",
    )
    assert m_r2["gate_outcome"] == "PENDING"

    _, m_r3 = advance_node_to_evidenced(
        median_dir_id,
        evidencer_client=evidencer3_client,
        evidence_payload={
            "metrics": {"accuracy": 0.93, "tier_3": 0.81},
            "status": "OK",
        },
        worker_id="item17-e3",
    )
    assert m_r3["gate_outcome"] == "COMMIT"

    advance_node_to_accepted(median_dir_id, reviewer_client=reviewer_client)

    detail_m = _get_node(proposer_client, node_m_id)
    metrics_m = detail_m["metrics"]
    assert isinstance(metrics_m, dict)
    assert set(metrics_m.keys()) == {"accuracy", "tier_3"}
    assert "tier_4" not in metrics_m
    assert float(metrics_m["accuracy"]) == pytest.approx(0.91, abs=1e-9)
    assert float(metrics_m["tier_3"]) == pytest.approx(0.78, abs=1e-9)

    frontier_m = proposer_client.get(
        f"{API_PREFIX}/directions/{median_dir_id}/frontier",
        params={"sort_by": "tier_3", "order": "desc"},
        auth=False,
    ).json_dict()["items"]
    assert len(frontier_m) == 1
    assert frontier_m[0]["node_id"] == node_m_id
    assert set(frontier_m[0]["metrics"].keys()) == {"accuracy", "tier_3"}
    assert float(frontier_m[0]["metrics"]["accuracy"]) == pytest.approx(0.91, abs=1e-9)
    assert float(frontier_m[0]["metrics"]["tier_3"]) == pytest.approx(0.78, abs=1e-9)

    # Part B: Verify default aggregation ("median") plus explicit mean / min / max
    # across present, optional-with-null, and all-null metrics.
    agg_dir = register_active_direction(
        admin_client,
        proposer_client=proposer_client,
        required_evidence_count=3,
        max_concurrent_leases=3,
        evidence_schema={
            "type": "object",
            "required": ["metrics", "status"],
            "properties": {
                "metrics": {
                    "type": "object",
                    "required": ["val"],
                    "properties": {
                        "val": {"type": "number"},
                        "opt": {"type": ["number", "null"]},
                        "empty": {"type": ["number", "null"]},
                    },
                    "additionalProperties": True,
                },
                "status": {"type": "string"},
            },
            "additionalProperties": True,
        },
        indexed_metrics={
            "val_default_median": {"pointer": "/metrics/val", "order": "desc"},
            "val_mean": {
                "pointer": "/metrics/val",
                "order": "desc",
                "aggregation": "mean",
            },
            "val_min": {
                "pointer": "/metrics/val",
                "order": "asc",
                "aggregation": "min",
            },
            "val_max": {
                "pointer": "/metrics/val",
                "order": "desc",
                "aggregation": "max",
            },
            "opt_mean": {
                "pointer": "/metrics/opt",
                "order": "desc",
                "aggregation": "mean",
            },
            "opt_min": {
                "pointer": "/metrics/opt",
                "order": "asc",
                "aggregation": "min",
            },
            "opt_max": {
                "pointer": "/metrics/opt",
                "order": "desc",
                "aggregation": "max",
            },
            "empty_mean": {
                "pointer": "/metrics/empty",
                "order": "desc",
                "aggregation": "mean",
            },
        },
    )
    agg_dir_id = str(agg_dir["direction_id"])

    node_agg = submit_proposal(proposer_client, agg_dir_id)
    node_agg_id = str(node_agg["node_id"])
    advance_node_to_verified(agg_dir_id, auditor_client=auditor_client)

    advance_node_to_evidenced(
        agg_dir_id,
        evidencer_client=evidencer_client,
        evidence_payload={
            "metrics": {"val": 10.0, "opt": 2.0, "empty": None},
            "status": "OK",
        },
        worker_id="item17-agg-e1",
    )
    advance_node_to_evidenced(
        agg_dir_id,
        evidencer_client=evidencer2_client,
        evidence_payload={
            "metrics": {"val": 20.0, "opt": None},
            "status": "OK",
        },
        worker_id="item17-agg-e2",
    )
    _, agg_commit = advance_node_to_evidenced(
        agg_dir_id,
        evidencer_client=evidencer3_client,
        evidence_payload={
            "metrics": {"val": 60.0, "opt": 8.0, "empty": None},
            "status": "OK",
        },
        worker_id="item17-agg-e3",
    )
    assert agg_commit["gate_outcome"] == "COMMIT"

    advance_node_to_accepted(agg_dir_id, reviewer_client=reviewer_client)

    detail_agg = _get_node(proposer_client, node_agg_id)
    metrics_agg = detail_agg["metrics"]
    assert isinstance(metrics_agg, dict)
    assert "empty_mean" not in metrics_agg
    assert set(metrics_agg.keys()) == {
        "val_default_median",
        "val_mean",
        "val_min",
        "val_max",
        "opt_mean",
        "opt_min",
        "opt_max",
    }
    assert float(metrics_agg["val_default_median"]) == pytest.approx(20.0, abs=1e-9)
    assert float(metrics_agg["val_mean"]) == pytest.approx(30.0, abs=1e-9)
    assert float(metrics_agg["val_min"]) == pytest.approx(10.0, abs=1e-9)
    assert float(metrics_agg["val_max"]) == pytest.approx(60.0, abs=1e-9)
    # Optional metric with [2.0, null, 8.0]: null omitted -> mean=5.0, min=2.0, max=8.0.
    assert float(metrics_agg["opt_mean"]) == pytest.approx(5.0, abs=1e-9)
    assert float(metrics_agg["opt_min"]) == pytest.approx(2.0, abs=1e-9)
    assert float(metrics_agg["opt_max"]) == pytest.approx(8.0, abs=1e-9)
