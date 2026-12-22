"""HTTP black-box conformance tests for v0.2 Tier 1 onboarding & PAT rules.

Covers invite/PAT lifecycle, prod 404 guards (free registration & test hooks),
enabled signup & anti-spoofing, unkeyed invite reuse 409, secret-minting
idempotency tombstones (including optional restart persistence), owner vs.
invitee bootstrap reputation, and strict PAT scope attenuation.

ZERO `src/avgrs` imports, ZERO SQLite or filesystem access.
"""

from __future__ import annotations

import os

import pytest

from ._http import API_PREFIX, ApiClient, assert_error
from ._v02 import (
    ARBITER_ROLES,
    WORKER_ROLES,
    delete_path,
    get_rep,
    invite_user,
    isolated_rep_cohort,
    register_user,
    require_v02_restart,
    require_v02_swarm,
    seed_rep,
    unique_name,
)


def test_production_v02_guards_return_404_when_prod_url_configured() -> None:
    """On AVGRS_PROD_BASE_URL (no --test-clock, enable_free_registration=False),
    POST /auth/register, /_test/reputation, and /_test/canaries return 404."""
    prod_url = os.environ.get("AVGRS_PROD_BASE_URL", "").strip()
    if not prod_url:
        pytest.skip("Set AVGRS_PROD_BASE_URL to verify v0.2 production 404 guards.")
    prod = ApiClient(prod_url, token=None, timeout=5.0)
    assert_error(
        prod.post(
            f"{API_PREFIX}/auth/register",
            json_body={"actor_id": "prod-blocked"},
            auth=False,
        ),
        404,
        "NOT_FOUND",
    )
    assert_error(
        prod.post(
            f"{API_PREFIX}/_test/reputation",
            json_body={"sponsor_actor_id": "nobody", "rep": 10.0},
            auth=False,
        ),
        404,
        "NOT_FOUND",
    )
    assert_error(
        prod.post(
            f"{API_PREFIX}/_test/canaries",
            json_body={
                "direction_id": "none",
                "payload": {"claim": "blocked"},
                "expected_verdict": "FAIL",
            },
            auth=False,
        ),
        404,
        "NOT_FOUND",
    )


def test_invite_and_pat_lifecycle_over_http() -> None:
    base_url, admin = require_v02_swarm()
    with isolated_rep_cohort(base_url, admin, pause_admin=False) as cohort:
        # 1. Admin creates one-time invite; non-admin is rejected with 403.
        uname = unique_name("Alice Lab")
        inv_resp = admin.post(
            f"{API_PREFIX}/admin/invites",
            json_body={
                "label": "friend-alice",
                "roles": list(WORKER_ROLES),
                "expires_in_sec": 3600,
            },
        )
        assert inv_resp.status == 201, inv_resp.text()
        invite_code = str(inv_resp.json_dict()["invite_code"])
        assert invite_code

        anon = ApiClient(base_url, token=None)
        acc = anon.post(
            f"{API_PREFIX}/invites/accept",
            json_body={"invite_code": invite_code, "username": uname},
            auth=False,
        )
        assert acc.status == 201, acc.text()
        alice_id = str(acc.json_dict()["actor_id"])
        cohort.append(alice_id)
        alice_pat = str(acc.json_dict()["token"])
        assert alice_pat.startswith("avgrs_pat_")
        assert alice_id == uname.lower().replace(" ", "-")

        # Unkeyed reuse of an accepted invite returns 409.
        reuse = anon.post(
            f"{API_PREFIX}/invites/accept",
            json_body={"invite_code": invite_code, "username": unique_name("clone")},
            auth=False,
        )
        assert reuse.status == 409, reuse.text()

        alice = ApiClient(base_url, token=alice_pat)
        assert_error(
            alice.post(
                f"{API_PREFIX}/admin/invites",
                json_body={
                    "label": "denied",
                    "roles": ["CONTRIBUTOR"],
                    "expires_in_sec": 300,
                },
            ),
            403,
            "FORBIDDEN",
        )

        # 2. Mint a child PAT sharing the same root actor_id / sponsor_actor_id.
        mint = alice.post(f"{API_PREFIX}/me/tokens", json_body={"label": "alice-gpu"})
        assert mint.status == 201, mint.text()
        gpu_data = mint.json_dict()
        gpu_token_id = str(gpu_data["token_id"])
        gpu_pat = str(gpu_data["token"])
        assert gpu_pat.startswith("avgrs_pat_")
        gpu = ApiClient(base_url, token=gpu_pat)
        assert gpu.get(f"{API_PREFIX}/me").json_dict()["actor_id"] == alice_id
        assert (
            gpu.get(f"{API_PREFIX}/me/reputation").json_dict()["sponsor_actor_id"]
            == alice_id
        )

        # 3. Listing returns metadata only (no plaintext tokens or token_hash).
        listed = alice.get(f"{API_PREFIX}/me/tokens")
        assert listed.status == 200, listed.text()
        items = listed.json_dict()["items"]
        assert len(items) == 2
        serialized = repr(items)
        assert alice_pat not in serialized
        assert gpu_pat not in serialized
        assert "token_hash" not in serialized

        # 4. Cross-user delete fails; owner revoke immediately yields 401.
        bob_id, _, bob = invite_user(base_url, admin, "bob", roles=["CONTRIBUTOR"])
        cohort.append(bob_id)
        cross = delete_path(bob, f"{API_PREFIX}/me/tokens/{gpu_token_id}")
        assert cross.status in {403, 404}, cross.text()

        revoke = delete_path(alice, f"{API_PREFIX}/me/tokens/{gpu_token_id}")
        assert revoke.status in {200, 204}, revoke.text()
        assert_error(gpu.get(f"{API_PREFIX}/me"), 401, "UNAUTHORIZED")


def test_free_registration_enabled_guards_and_reputation_read() -> None:
    base_url, admin = require_v02_swarm()
    anon = ApiClient(base_url, token=None)
    assert_error(
        anon.get(f"{API_PREFIX}/me/reputation", auth=False), 401, "UNAUTHORIZED"
    )

    with isolated_rep_cohort(base_url, admin, pause_admin=False) as cohort:
        actor_id, token, client = register_user(base_url, "swarm-reg")
        cohort.append(actor_id)
        assert token.startswith("avgrs_pat_")
        me = client.get(f"{API_PREFIX}/me").json_dict()
        assert me["actor_id"] == actor_id
        assert "SYSTEM_ADMIN" not in me["roles"]
        assert "DIRECTION_ADMIN" not in me["roles"]

        # Duplicate actor_id rejected with 409.
        dup = anon.post(
            f"{API_PREFIX}/auth/register",
            json_body={"actor_id": actor_id},
            auth=False,
        )
        assert dup.status == 409, dup.text()

        # Sponsor spoofing rejected with 400 or 403.
        spoof = anon.post(
            f"{API_PREFIX}/auth/register",
            json_body={
                "actor_id": unique_name("evil"),
                "sponsor_actor_id": actor_id,
            },
            auth=False,
        )
        assert spoof.status in {400, 403}, spoof.text()

        # Seeded reputation is readable via GET /api/v1/me/reputation.
        rep = get_rep(client)
        assert rep is not None and rep >= 0.0


def test_owner_vs_invitee_bootstrap_reputation() -> None:
    base_url, admin = require_v02_swarm()
    owner_rep = get_rep(admin)
    assert owner_rep is not None
    # Swarm profile configures dispute_min_rep=20.0, repin_min_rep=40.0, initial=15.0.
    assert owner_rep >= 40.0

    with isolated_rep_cohort(base_url, admin, pause_admin=False) as cohort:
        invitee_id, _, invitee = invite_user(
            base_url, admin, "ordinary", roles=ARBITER_ROLES
        )
        cohort.append(invitee_id)
        invitee_rep = get_rep(invitee)
        assert invitee_rep is not None
        assert invitee_rep == pytest.approx(15.0)
        assert owner_rep > invitee_rep


def test_pat_scope_attenuation_and_no_silent_admin_inheritance() -> None:
    base_url, admin = require_v02_swarm()
    narrow_resp = admin.post(
        f"{API_PREFIX}/me/tokens",
        json_body={
            "label": "narrow-admin-pat",
            "scopes": ["READ_DIRECTION", "READ_OBSERVABILITY"],
        },
    )
    assert narrow_resp.status == 201, narrow_resp.text()
    narrow_id = str(narrow_resp.json_dict()["token_id"])
    narrow = ApiClient(base_url, token=str(narrow_resp.json_dict()["token"]))

    sibling_resp = admin.post(
        f"{API_PREFIX}/me/tokens",
        json_body={"label": "sibling-pat", "scopes": ["READ_DIRECTION"]},
    )
    assert sibling_resp.status == 201, sibling_resp.text()
    sibling_id = str(sibling_resp.json_dict()["token_id"])

    try:
        # Cannot inherit admin privilege to create invites.
        assert_error(
            narrow.post(
                f"{API_PREFIX}/admin/invites",
                json_body={
                    "label": "nope",
                    "roles": ["CONTRIBUTOR"],
                    "expires_in_sec": 300,
                },
            ),
            403,
            "FORBIDDEN",
        )
        # Cannot mint broader or unscoped PATs from a narrow PAT.
        assert_error(
            narrow.post(f"{API_PREFIX}/me/tokens", json_body={"label": "escalate"}),
            403,
            "FORBIDDEN",
        )
        assert_error(
            narrow.post(
                f"{API_PREFIX}/me/tokens",
                json_body={"label": "broader", "scopes": ["SUBMIT_PROPOSAL"]},
            ),
            403,
            "FORBIDDEN",
        )
        # Cannot revoke sibling PAT without explicit MANAGE_TOKENS scope.
        assert_error(
            delete_path(narrow, f"{API_PREFIX}/me/tokens/{sibling_id}"),
            403,
            "FORBIDDEN",
        )
    finally:
        delete_path(admin, f"{API_PREFIX}/me/tokens/{narrow_id}")
        delete_path(admin, f"{API_PREFIX}/me/tokens/{sibling_id}")


def _exercise_secret_minting_tombstones(
    base_url: str, admin: ApiClient, *, restart_fn=None
) -> None:
    anon = ApiClient(base_url, token=None)
    inv_key = unique_name("inv-k")
    inv_body = {
        "label": "tombstone-inv",
        "roles": ["CONTRIBUTOR", "AUDITOR"],
        "expires_in_sec": 3600,
    }
    r1 = admin.post(f"{API_PREFIX}/admin/invites", json_body=inv_body, idem_key=inv_key)
    assert r1.status == 201, r1.text()
    invite_code = str(r1.json_dict()["invite_code"])

    acc_key = unique_name("acc-k")
    acc_body = {"invite_code": invite_code, "username": unique_name("tomb-alice")}
    r2 = anon.post(
        f"{API_PREFIX}/invites/accept", json_body=acc_body, auth=False, idem_key=acc_key
    )
    assert r2.status == 201, r2.text()
    alice_id = str(r2.json_dict()["actor_id"])
    alice = ApiClient(base_url, token=str(r2.json_dict()["token"]))

    reg_key = unique_name("reg-k")
    reg_body = {"actor_id": unique_name("tomb-reg")}
    r3 = anon.post(
        f"{API_PREFIX}/auth/register", json_body=reg_body, auth=False, idem_key=reg_key
    )
    assert r3.status == 201, r3.text()
    reg_id = str(r3.json_dict()["actor_id"])

    mint_key = unique_name("mint-k")
    mint_body = {"label": "tomb-child"}
    r4 = alice.post(f"{API_PREFIX}/me/tokens", json_body=mint_body, idem_key=mint_key)
    assert r4.status == 201, r4.text()

    try:
        if restart_fn is not None:
            restart_fn()
        assert (
            admin.post(
                f"{API_PREFIX}/admin/invites", json_body=inv_body, idem_key=inv_key
            ).status
            == 409
        )
        assert (
            anon.post(
                f"{API_PREFIX}/invites/accept",
                json_body=acc_body,
                auth=False,
                idem_key=acc_key,
            ).status
            == 409
        )
        assert (
            anon.post(
                f"{API_PREFIX}/auth/register",
                json_body=reg_body,
                auth=False,
                idem_key=reg_key,
            ).status
            == 409
        )
        assert (
            alice.post(
                f"{API_PREFIX}/me/tokens", json_body=mint_body, idem_key=mint_key
            ).status
            == 409
        )
    finally:
        seed_rep(base_url, alice_id, 0.0)
        seed_rep(base_url, reg_id, 0.0)


def test_secret_minting_endpoints_return_409_on_idempotency_retry() -> None:
    base_url, admin = require_v02_swarm()
    _exercise_secret_minting_tombstones(base_url, admin)


def test_secret_minting_tombstones_persist_across_restart() -> None:
    base_url, admin = require_v02_swarm()
    restart = require_v02_restart(base_url)
    _exercise_secret_minting_tombstones(base_url, admin, restart_fn=restart)
