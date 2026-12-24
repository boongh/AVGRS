"""Shared HTTP-only helpers for v0.2 Tier 1 & Tier 2 conformance tests.

CRITICAL INVARIANT: Never import anything from `src/avgrs` or access SQLite or
the local filesystem here. All communication goes strictly over HTTP using the
stdlib-only `ApiClient` from `._http`.
"""

from __future__ import annotations

import http.client
import os
import subprocess
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import pytest

from ._http import (
    API_PREFIX,
    ApiClient,
    advance_clock,
    assert_error,
    claim_lease_ok,
    idempotency_key,
)

DEFAULT_V02_ADMIN_TOKEN = "avgrs-v02-admin-token"
DEFAULT_V02_CANARY_ADMIN_TOKEN = "avgrs-v02-canary-admin-token"

WORKER_ROLES: tuple[str, ...] = ("CONTRIBUTOR", "AUDITOR", "EVIDENCER", "REVIEWER")
ARBITER_ROLES: tuple[str, ...] = (*WORKER_ROLES, "DISPUTE_ARBITER")


def unique_name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _require_profile(
    url_env: str, token_env: str, default_token: str
) -> tuple[str, ApiClient]:
    raw_url = os.environ.get(url_env, "").strip()
    if not raw_url:
        pytest.skip(f"Set {url_env} to run v0.2 black-box conformance tests.")
    base_url = raw_url.rstrip("/")
    health = ApiClient(base_url, token=None, timeout=5.0).get(
        f"{API_PREFIX}/health", auth=False
    )
    assert health.status == 200, health.text()
    assert health.json_dict().get("status") == "ok"
    admin = ApiClient(base_url, token=os.environ.get(token_env, default_token))
    return base_url, admin


def require_v02_swarm() -> tuple[str, ApiClient]:
    """Return `(base_url, admin_client)` for the v0.2 swarm profile."""
    return _require_profile(
        "AVGRS_V02_BASE_URL", "AVGRS_V02_ADMIN_TOKEN", DEFAULT_V02_ADMIN_TOKEN
    )


def require_v02_canary() -> tuple[str, ApiClient]:
    """Return `(base_url, admin_client)` for the `initial_rep=0.0` canary profile."""
    return _require_profile(
        "AVGRS_V02_CANARY_BASE_URL",
        "AVGRS_V02_CANARY_ADMIN_TOKEN",
        DEFAULT_V02_CANARY_ADMIN_TOKEN,
    )


def require_v02_restart(base_url: str):
    """Return restart callable bound to `AVGRS_V02_RESTART_CMD`, or skip."""
    restart_cmd = os.environ.get("AVGRS_V02_RESTART_CMD", "").strip()
    if not restart_cmd:
        pytest.skip(
            "Set AVGRS_V02_RESTART_CMD to verify secret-minting tombstone "
            "persistence across server restarts."
        )
    timeout_sec = float(os.environ.get("AVGRS_RESTART_TIMEOUT_SEC", "30.0"))

    def _restart() -> None:
        proc = subprocess.run(
            restart_cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=max(timeout_sec, 10.0),
            check=False,
        )
        if proc.returncode != 0:
            pytest.fail(
                f"AVGRS_V02_RESTART_CMD failed (exit {proc.returncode}): "
                f"stdout={proc.stdout!r}, stderr={proc.stderr!r}"
            )
        probe = ApiClient(base_url, token=None, timeout=5.0)
        deadline = time.monotonic() + timeout_sec
        last_error = "no health response"
        while time.monotonic() < deadline:
            try:
                resp = probe.get(f"{API_PREFIX}/health", auth=False)
                if resp.status == 200 and resp.json_dict().get("status") == "ok":
                    return
                last_error = f"HTTP {resp.status}: {resp.text()}"
            except (OSError, http.client.HTTPException, AssertionError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(0.1)
        pytest.fail(
            f"Server at {base_url!r} did not recover within {timeout_sec:.1f}s "
            f"({last_error})."
        )

    return _restart


def register_user(
    base_url: str,
    prefix: str = "user",
    *,
    exact_id: str | None = None,
    idem_key: str | None = None,
) -> tuple[str, str, ApiClient]:
    actor_id = exact_id if exact_id is not None else unique_name(prefix)
    anon = ApiClient(base_url, token=None)
    resp = anon.post(
        f"{API_PREFIX}/auth/register",
        json_body={"actor_id": actor_id},
        auth=False,
        idem_key=idem_key,
    )
    assert resp.status == 201, resp.text()
    data = resp.json_dict()
    token = str(data["token"])
    return str(data["actor_id"]), token, ApiClient(base_url, token=token)


def invite_user(
    base_url: str,
    admin_client: ApiClient,
    prefix: str = "invited",
    *,
    roles: Sequence[str] = WORKER_ROLES,
    expires_in_sec: float = 3600.0,
    existing_actor_id: str | None = None,
    exact_username: str | None = None,
    invite_idem_key: str | None = None,
    accept_idem_key: str | None = None,
) -> tuple[str, str, ApiClient]:
    username = exact_username if exact_username is not None else unique_name(prefix)
    body: dict[str, object] = {
        "label": f"invite-{username}",
        "roles": list(roles),
        "expires_in_sec": expires_in_sec,
    }
    if existing_actor_id is not None:
        body["existing_actor_id"] = existing_actor_id
    inv = admin_client.post(
        f"{API_PREFIX}/admin/invites",
        json_body=body,
        idem_key=invite_idem_key,
    )
    assert inv.status == 201, inv.text()
    code = str(inv.json_dict()["invite_code"])
    anon = ApiClient(base_url, token=None)
    acc = anon.post(
        f"{API_PREFIX}/invites/accept",
        json_body={"invite_code": code, "username": username},
        auth=False,
        idem_key=accept_idem_key,
    )
    assert acc.status == 201, acc.text()
    data = acc.json_dict()
    token = str(data["token"])
    return str(data["actor_id"]), token, ApiClient(base_url, token=token)


def get_rep(client: ApiClient) -> float | None:
    resp = client.get(f"{API_PREFIX}/me/reputation")
    assert resp.status == 200, resp.text()
    raw = resp.json_dict()["rep"]
    return None if raw is None else float(raw)


def seed_rep(
    base_url: str,
    sponsor_actor_id: str,
    rep: float,
    *,
    created_at: float | None = None,
) -> dict[str, object]:
    anon = ApiClient(base_url, token=None)
    body: dict[str, object] = {"sponsor_actor_id": sponsor_actor_id, "rep": rep}
    if created_at is not None:
        body["created_at"] = created_at
    resp = anon.post(f"{API_PREFIX}/_test/reputation", json_body=body, auth=False)
    assert resp.status == 200, resp.text()
    return resp.json_dict()


def register_canary(
    base_url: str,
    direction_id: str,
    payload: dict[str, object],
    expected_verdict: str,
) -> str:
    anon = ApiClient(base_url, token=None)
    resp = anon.post(
        f"{API_PREFIX}/_test/canaries",
        json_body={
            "direction_id": direction_id,
            "payload": payload,
            "expected_verdict": expected_verdict,
        },
        auth=False,
    )
    assert resp.status == 201, resp.text()
    return str(resp.json_dict()["canary_id"])


def delete_path(client: ApiClient, path: str):
    return client.request("DELETE", path)


@contextmanager
def isolated_rep_cohort(
    base_url: str,
    admin_client: ApiClient,
    *,
    pause_admin: bool = True,
) -> Iterator[list[str]]:
    """Zero rep of all cohort actors (and optionally restore admin) on exit."""
    created: list[str] = []
    admin_id = str(admin_client.get(f"{API_PREFIX}/me").json_dict()["actor_id"])
    prior_admin_rep = get_rep(admin_client)
    if pause_admin:
        seed_rep(base_url, admin_id, 0.0)
    try:
        yield created
    finally:
        # Flush matured credits (and refill rate limiter) before zeroing cohort rep
        # so prior CREDIT_PENDING rows cannot resurrect torn-down actors later.
        try:
            advance_clock(ApiClient(base_url, token=None), 61.0)
            claim_optional(
                admin_client,
                "SEMANTIC_AUDIT",
                "__v02_flush__",
                worker_id="teardown-flush",
            )
        except Exception:  # noqa: BLE001
            pass
        for aid in created:
            seed_rep(base_url, aid, 0.0)
        if pause_admin and prior_admin_rep is not None:
            seed_rep(base_url, admin_id, prior_admin_rep)


def create_direction(
    admin_client: ApiClient,
    *,
    role_separation_mode: str = "STRICT_NODE",
    credit_settlement_mode: str = "ON_TERMINAL",
    blind_review_leases: bool = False,
    appeal_cooldown_sec: float = 30.0,
    allow_self_attestation: bool = False,
    required_evidence_count: int = 1,
    dispute_ttl: float = 600.0,
    proposal_sec: float = 600.0,
) -> dict[str, object]:
    direction_id = unique_name("v02-dir")
    resp = admin_client.post(
        f"{API_PREFIX}/directions",
        json_body={
            "direction_id": direction_id,
            "title": f"v0.2 Conformance {direction_id}",
            "hypothesis_schema": {
                "type": "object",
                "required": ["claim"],
                "properties": {"claim": {"type": "string"}},
            },
            "verification_rubric": "Verify claim against fixtures.",
            "execution_profile": {
                "runner_type": "conformance/v02",
                "input_slots": [],
                "evidence_schema": {
                    "type": "object",
                    "required": ["score"],
                    "properties": {"score": {"type": "number"}},
                },
                "output_slots": [],
            },
            "acceptance_criteria": {"mode": "REVIEWER_LEASE"},
            "stage_ttls": {
                "proposal_sec": proposal_sec,
                "verified_sec": 600.0,
                "evidenced_sec": 600.0,
            },
            "dispute_ttl": dispute_ttl,
            "appeal_cooldown_sec": appeal_cooldown_sec,
            "allow_self_attestation": allow_self_attestation,
            "required_evidence_count": required_evidence_count,
            "max_concurrent_leases": 2,
            "role_separation_mode": role_separation_mode,
            "credit_settlement_mode": credit_settlement_mode,
            "blind_review_leases": blind_review_leases,
        },
        idem_key=idempotency_key("v02-dir"),
    )
    assert resp.status == 201, resp.text()
    data = resp.json_dict()
    if data.get("status") == "PENDING_APPROVAL":
        app = admin_client.post(
            f"{API_PREFIX}/directions/{direction_id}/approve",
            json_body={},
            idem_key=idempotency_key("v02-app"),
        )
        assert app.status == 200, app.text()
        return app.json_dict()
    return data


def create_node(
    client: ApiClient,
    direction_id: str,
    claim: str,
    *,
    lineage_kind: str = "NOVEL",
    parents: Sequence[dict[str, str]] = (),
    idem_key: str | None = None,
) -> dict[str, object]:
    resp = client.post(
        f"{API_PREFIX}/directions/{direction_id}/nodes",
        json_body={
            "lineage_kind": lineage_kind,
            "parents": list(parents),
            "payload": {"claim": claim},
        },
        idem_key=idem_key or idempotency_key("v02-node"),
    )
    assert resp.status == 201, resp.text()
    return resp.json_dict()


def claim_optional(
    client: ApiClient,
    work_kind: str,
    direction_id: str,
    *,
    requested_ttl_sec: float | None = None,
    worker_id: str = "w",
) -> dict[str, object] | None:
    body: dict[str, object] = {
        "work_kind": work_kind,
        "worker_id": worker_id,
        "direction_ids": [direction_id],
    }
    if requested_ttl_sec is not None:
        body["requested_ttl_sec"] = requested_ttl_sec
    resp = client.post(f"{API_PREFIX}/leases/claim", json_body=body)
    if resp.status == 204:
        return None
    assert resp.status == 200, resp.text()
    return resp.json_dict()


def claim_until_hit(
    clients: Sequence[ApiClient],
    work_kind: str,
    direction_id: str,
    *,
    requested_ttl_sec: float | None = None,
    worker_prefix: str = "w",
) -> list[tuple[ApiClient, dict[str, object]]]:
    hits: list[tuple[ApiClient, dict[str, object]]] = []
    for idx, client in enumerate(clients):
        lease = claim_optional(
            client,
            work_kind,
            direction_id,
            requested_ttl_sec=requested_ttl_sec,
            worker_id=f"{worker_prefix}-{idx}",
        )
        if lease is not None:
            hits.append((client, lease))
    return hits


def submit_audit(
    client: ApiClient,
    lease: dict[str, object],
    verdict: str = "PASS",
    *,
    idem_key: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "verdict": verdict,
        "rubric_receipt": {"checked": True},
    }
    if verdict == "FAIL":
        payload["reason_code"] = "AUDIT_FAIL"
    resp = client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "payload": payload,
        },
        idem_key=idem_key or idempotency_key("v02-aud"),
    )
    assert resp.status == 200, resp.text()
    return resp.json_dict()


def submit_evidence(
    client: ApiClient,
    lease: dict[str, object],
    score: float = 1.0,
    *,
    idem_key: str | None = None,
) -> dict[str, object]:
    resp = client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "evidence_payload": {"score": score},
        },
        idem_key=idem_key or idempotency_key("v02-ev"),
    )
    assert resp.status == 200, resp.text()
    return resp.json_dict()


def submit_review(
    client: ApiClient,
    lease: dict[str, object],
    verdict: str = "PASS",
    *,
    idem_key: str | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "verdict": verdict,
        "review_receipt": {"checked": True},
    }
    if verdict == "FAIL":
        payload["reason_code"] = "REVIEW_FAIL"
    resp = client.post(
        f"{API_PREFIX}/leases/{lease['lease_id']}/submit",
        json_body={
            "claim_token": lease["claim_token"],
            "payload": payload,
        },
        idem_key=idem_key or idempotency_key("v02-rev"),
    )
    assert resp.status == 200, resp.text()
    return resp.json_dict()


def advance_to_accepted(
    direction_id: str,
    *,
    proposer: ApiClient,
    auditor: ApiClient,
    evidencer: ApiClient,
    reviewer: ApiClient,
    claim: str,
    lineage_kind: str = "NOVEL",
    parents: Sequence[dict[str, str]] = (),
    score: float = 1.0,
) -> tuple[str, str]:
    node = create_node(
        proposer,
        direction_id,
        claim,
        lineage_kind=lineage_kind,
        parents=parents,
    )
    node_id = str(node["node_id"])
    la = claim_lease_ok(auditor, "SEMANTIC_AUDIT", direction_ids=[direction_id])
    submit_audit(auditor, la, "PASS")
    le = claim_lease_ok(evidencer, "EVIDENCE_RUN", direction_ids=[direction_id])
    submit_evidence(evidencer, le, score)
    lr = claim_lease_ok(reviewer, "ACCEPTANCE_REVIEW", direction_ids=[direction_id])
    res = submit_review(reviewer, lr, "PASS")
    assert res["effective_stage"] == "ACCEPTED"
    return node_id, str(res["tx_ids"][0])


def reserve_reviewers(base_url, admin, cohort):
    """Register independent sponsors before node creation for the assignment cutoff."""
    pair = []
    for _ in range(2):
        actor, _, client = invite_user(
            base_url, admin, "replacement", roles=ARBITER_ROLES
        )
        cohort.append(actor)
        seed_rep(base_url, actor, 0)
        pair.append((actor, client))
    return pair


def reaccept(base_url, direction_id, node_id, reviewers):
    assert len(reviewers) == 2
    for i, (actor, client) in enumerate(reviewers):
        seed_rep(base_url, actor, 18)
        lease = claim_lease_ok(
            client, "ACCEPTANCE_REVIEW", direction_ids=[direction_id]
        )
        assert lease["node_id"] == node_id
        res = submit_review(client, lease)
        seed_rep(base_url, actor, 0)
        if i == 0:
            assert res["gate_outcome"] == "PENDING" and res["tx_ids"] == []
    assert res["effective_stage"] == "ACCEPTED"
    return str(res["tx_ids"][0])


def replace_parent_acceptance(
    base_url: str,
    direction_id: str,
    node_id: str,
    old_tx_id: str,
    *,
    opener: ApiClient,
    arbiter: ApiClient,
    reviewers: Sequence[tuple[str, ApiClient]],
    cooldown_sec: float,
    arb_id: str | None = None,
) -> str:
    d_resp = opener.post(
        f"{API_PREFIX}/nodes/{node_id}/disputes",
        json_body={
            "target_tx_id": old_tx_id,
            "reason_code": "REVISE_PARENT",
            "rationale": "Replace parent acceptance.",
        },
        idem_key=idempotency_key("v02-disp"),
    )
    assert d_resp.status == 201, d_resp.text()
    ld = claim_lease_ok(arbiter, "DISPUTE_REVIEW", direction_ids=[direction_id])
    u_resp = arbiter.post(
        f"{API_PREFIX}/leases/{ld['lease_id']}/submit",
        json_body={
            "claim_token": ld["claim_token"],
            "verdict": "UPHOLD_ROLLBACK",
            "reason_code": "REVISE_PARENT",
            "adjudication_receipt": {"ok": True},
        },
        idem_key=idempotency_key("v02-undo"),
    )
    assert u_resp.status == 200, u_resp.text()
    # Keep arbiter from drawing the replacement ACCEPTANCE_REVIEW slot.
    if arb_id is not None:
        seed_rep(base_url, arb_id, 0.0)

    advance_clock(ApiClient(base_url, token=None), cooldown_sec + 1.0)
    tx_id = reaccept(base_url, direction_id, node_id, reviewers)
    if arb_id is not None:
        seed_rep(base_url, arb_id, 25.0)
    return tx_id


def assert_not_found_on_node_and_events(client: ApiClient, masked_id: str) -> None:
    assert_error(client.get(f"{API_PREFIX}/nodes/{masked_id}"), 404, "NOT_FOUND")
    assert_error(client.get(f"{API_PREFIX}/nodes/{masked_id}/events"), 404, "NOT_FOUND")
