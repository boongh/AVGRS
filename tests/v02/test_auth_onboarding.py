"""LOCKED v0.2-T (§9.1): `SqliteTokenAuthPolicy`, invites, PATs & free registration.

Locked v0.2 contracts tested here:
- `Actor.sponsor_actor_id: str | None = None` (defaults to `actor_id`; helper
  `actor.effective_actor_id` returns `sponsor_actor_id or actor_id`).
- `SqliteTokenAuthPolicy` implements `AuthPolicy` using three additive SQLite tables:
  `users`, `api_tokens` (salted SHA-256 hashes only — never plaintext), `invites`
  (one-time hashed invite codes).
- Five invite/PAT HTTP endpoints:
  - `POST /api/v1/admin/invites` (admin-only)
  - `POST /api/v1/invites/accept` (public, rate-limited, atomic single-use)
  - `POST /api/v1/me/tokens` (authenticated, same root `actor_id`/`sponsor_actor_id`)
  - `GET /api/v1/me/tokens` (authenticated, metadata only — no token/hash)
  - `DELETE /api/v1/me/tokens/{token_id}` (authenticated, immediate revocation)
- Separate config-gated prototype free-registration endpoint:
  - `POST /api/v1/auth/register` (`ServerConfig.enable_free_registration=False` by
    default -> `404 NOT_FOUND` matching the `--test-clock` production guard).
  - When enabled, allows free `actor_id` signup (never granting admin roles, never
    accepting a spoofed `sponsor_actor_id`, enforcing duplicate-ID rejection and rate
    limits, and seeding `actor_reputation`).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from avgrs.protocol.errors import ApiErrorCode
from avgrs.server.app import ServerConfig, create_app
from avgrs.service import (
    Actor,
    ActorRole,
    AuthAction,
    AuthPolicy,
    InMemoryRateLimiter,
    ServiceError,
    SqliteTokenAuthPolicy,
    WorkKind,
)
from avgrs.service import TestClock as DeterministicClock


def _make_auth_policy(
    tmp_path: Path,
    *,
    enable_free_registration: bool = False,
    rate_limiter: InMemoryRateLimiter | None = None,
) -> tuple[SqliteTokenAuthPolicy, DeterministicClock, Path]:
    db_path = tmp_path / "auth.sqlite3"
    clock = DeterministicClock(1_700_000_000.0)
    policy = SqliteTokenAuthPolicy(
        db_path=str(db_path),
        clock=clock,
        rate_limiter=rate_limiter
        or InMemoryRateLimiter(capacity=100, refill_per_sec=1.0),
        enable_free_registration=enable_free_registration,
    )
    return policy, clock, db_path


def _make_auth_app(
    tmp_path: Path,
    *,
    enable_free_registration: bool = False,
    bootstrap_admin_token: str = "avgrs-bootstrap-admin-token",
    enable_test_clock: bool = True,
) -> tuple[TestClient, Path]:
    db_path = tmp_path / "server.sqlite3"
    blob_root = tmp_path / "blobs"
    cfg = ServerConfig(
        db_path=str(db_path),
        blob_root=str(blob_root),
        enable_test_clock=enable_test_clock,
        use_sqlite_auth=True,
        bootstrap_admin_token=bootstrap_admin_token,
        enable_free_registration=enable_free_registration,
    )
    app = create_app(config=cfg, enable_test_clock=enable_test_clock)
    return TestClient(app), db_path


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestActorSponsorScoping:
    def test_sponsor_actor_id_defaults_to_actor_id(self):
        actor = Actor("alice", frozenset({ActorRole.CONTRIBUTOR}))
        assert actor.sponsor_actor_id is None
        assert actor.effective_actor_id == "alice"

    def test_explicit_sponsor_actor_id_overrides_effective_identity(self):
        bot = Actor(
            "alice-gpu-1",
            frozenset({ActorRole.EVIDENCER}),
            sponsor_actor_id="alice",
        )
        assert bot.sponsor_actor_id == "alice"
        assert bot.effective_actor_id == "alice"


class TestSqliteTokenAuthPolicyContract:
    def test_implements_auth_policy_and_hashes_tokens_and_invites(self, tmp_path: Path):
        policy, clock, db_path = _make_auth_policy(tmp_path)
        assert isinstance(policy, AuthPolicy)

        admin_actor, admin_pat = policy.bootstrap_admin(
            actor_id="owner", display_name="Owner"
        )
        assert admin_actor.actor_id == "owner"
        assert admin_actor.effective_actor_id == "owner"
        assert admin_actor.has_role(ActorRole.SYSTEM_ADMIN)
        assert admin_pat.startswith("avgrs_pat_")

        invite_code = policy.create_invite(
            created_by=admin_actor,
            label="alice-invite",
            roles=frozenset(
                {
                    ActorRole.CONTRIBUTOR,
                    ActorRole.AUDITOR,
                    ActorRole.EVIDENCER,
                    ActorRole.REVIEWER,
                }
            ),
            expires_at=clock.now() + 3600.0,
        )
        alice, alice_pat = policy.accept_invite(
            invite_code=invite_code, username="Alice Smith"
        )
        assert alice.actor_id == "alice-smith"
        assert alice.effective_actor_id == "alice-smith"
        assert alice_pat.startswith("avgrs_pat_")

        # Raw secrets must NEVER be stored in SQLite.
        conn = sqlite3.connect(str(db_path))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert {"users", "api_tokens", "invites"} <= tables
            token_dump = repr(conn.execute("SELECT * FROM api_tokens").fetchall())
            invite_dump = repr(conn.execute("SELECT * FROM invites").fetchall())
            assert admin_pat not in token_dump
            assert alice_pat not in token_dump
            assert invite_code not in invite_dump
        finally:
            conn.close()

        # Round-trip authenticate resolves canonical root identity.
        authed = policy.authenticate(f"Bearer {alice_pat}")
        assert authed.actor_id == "alice-smith"
        assert authed.effective_actor_id == "alice-smith"

    def test_invite_is_single_use_and_expires(self, tmp_path: Path):
        policy, clock, _ = _make_auth_policy(tmp_path)
        admin, _ = policy.bootstrap_admin(actor_id="owner", display_name="Owner")

        code = policy.create_invite(
            created_by=admin,
            label="one-shot",
            roles=frozenset({ActorRole.CONTRIBUTOR}),
            expires_at=clock.now() + 60.0,
        )
        policy.accept_invite(invite_code=code, username="bob")
        with pytest.raises(ServiceError) as exc_info:
            policy.accept_invite(invite_code=code, username="bob-clone")
        assert exc_info.value.status_code in {400, 404, 409}

        expiring = policy.create_invite(
            created_by=admin,
            label="stale",
            roles=frozenset({ActorRole.CONTRIBUTOR}),
            expires_at=clock.now() + 30.0,
        )
        clock.advance(60.0)
        with pytest.raises(ServiceError) as exc_info:
            policy.accept_invite(invite_code=expiring, username="carol")
        assert exc_info.value.status_code in {400, 403, 404, 409, 410}

    def test_existing_actor_id_invite_supports_recovery(self, tmp_path: Path):
        policy, clock, _ = _make_auth_policy(tmp_path)
        admin, _ = policy.bootstrap_admin(actor_id="owner", display_name="Owner")

        invite1 = policy.create_invite(
            created_by=admin,
            label="initial",
            roles=frozenset({ActorRole.CONTRIBUTOR, ActorRole.EVIDENCER}),
            expires_at=clock.now() + 3600.0,
        )
        alice1, pat1 = policy.accept_invite(invite_code=invite1, username="alice")
        recovery = policy.create_invite(
            created_by=admin,
            label="recovery",
            roles=frozenset({ActorRole.CONTRIBUTOR, ActorRole.EVIDENCER}),
            existing_actor_id=alice1.actor_id,
            expires_at=clock.now() + 3600.0,
        )
        alice2, pat2 = policy.accept_invite(invite_code=recovery, username="ignored")
        assert alice2.actor_id == alice1.actor_id
        assert pat2 != pat1
        assert policy.authenticate(f"Bearer {pat2}").effective_actor_id == "alice"

    def test_token_expiry_revocation_and_disabled_user(self, tmp_path: Path):
        policy, clock, _ = _make_auth_policy(tmp_path)
        admin, _ = policy.bootstrap_admin(actor_id="owner", display_name="Owner")
        invite = policy.create_invite(
            created_by=admin,
            label="alice",
            roles=frozenset({ActorRole.CONTRIBUTOR, ActorRole.AUDITOR}),
            expires_at=clock.now() + 3600.0,
        )
        alice, _ = policy.accept_invite(invite_code=invite, username="alice")
        meta, raw_pat = policy.mint_token(
            actor=alice,
            label="short-lived",
            expires_at=clock.now() + 30.0,
        )
        assert policy.authenticate(f"Bearer {raw_pat}").actor_id == "alice"

        # Immediate revocation.
        policy.revoke_token(actor=alice, token_id=meta.token_id)
        with pytest.raises(ServiceError) as exc_info:
            policy.authenticate(f"Bearer {raw_pat}")
        assert exc_info.value.code is ApiErrorCode.UNAUTHORIZED

        # Expiration check.
        _, expiring_pat = policy.mint_token(
            actor=alice,
            label="expiring",
            expires_at=clock.now() + 10.0,
        )
        clock.advance(20.0)
        with pytest.raises(ServiceError) as exc_info:
            policy.authenticate(f"Bearer {expiring_pat}")
        assert exc_info.value.code is ApiErrorCode.UNAUTHORIZED

        # Disabled user cannot authenticate even with an unexpired token.
        _, live_pat = policy.mint_token(
            actor=alice,
            label="long-lived",
            expires_at=clock.now() + 3600.0,
        )
        policy.disable_user(actor=admin, target_actor_id="alice")
        with pytest.raises(ServiceError) as exc_info:
            policy.authenticate(f"Bearer {live_pat}")
        assert exc_info.value.code is ApiErrorCode.UNAUTHORIZED

    def test_scoped_token_restricts_actions(self, tmp_path: Path):
        policy, clock, _ = _make_auth_policy(tmp_path)
        admin, _ = policy.bootstrap_admin(actor_id="owner", display_name="Owner")
        invite = policy.create_invite(
            created_by=admin,
            label="alice",
            roles=frozenset(
                {ActorRole.CONTRIBUTOR, ActorRole.EVIDENCER, ActorRole.REVIEWER}
            ),
            expires_at=clock.now() + 3600.0,
        )
        alice, _ = policy.accept_invite(invite_code=invite, username="alice")
        _, scoped_pat = policy.mint_token(
            actor=alice,
            label="evidencer-only",
            scopes=frozenset({AuthAction.CLAIM_LEASE}),
        )
        scoped_actor = policy.authenticate(f"Bearer {scoped_pat}")
        assert scoped_actor.effective_actor_id == "alice"

        policy.authorize(
            scoped_actor,
            AuthAction.CLAIM_LEASE,
            work_kind=WorkKind.EVIDENCE_RUN,
            now=clock.now(),
        )
        with pytest.raises(ServiceError) as exc_info:
            policy.authorize(
                scoped_actor,
                AuthAction.SUBMIT_PROPOSAL,
                now=clock.now(),
            )
        assert exc_info.value.code is ApiErrorCode.FORBIDDEN


class TestInviteAndPatHttpEndpoints:
    def test_full_invite_and_pat_lifecycle_over_http(self, tmp_path: Path):
        client, db_path = _make_auth_app(tmp_path, enable_free_registration=False)
        admin_h = _auth_header("avgrs-bootstrap-admin-token")

        # 1. Admin creates one-time invite.
        inv_resp = client.post(
            "/api/v1/admin/invites",
            headers=admin_h,
            json={
                "label": "friend-alice",
                "roles": ["CONTRIBUTOR", "AUDITOR", "EVIDENCER", "REVIEWER"],
                "expires_in_sec": 3600,
            },
        )
        assert inv_resp.status_code == 201, inv_resp.text
        invite_code = inv_resp.json()["invite_code"]
        assert invite_code

        # 2. Public invite acceptance creates slugged actor and returns PAT once.
        acc_resp = client.post(
            "/api/v1/invites/accept",
            json={"invite_code": invite_code, "username": "Alice Lab"},
        )
        assert acc_resp.status_code == 201, acc_resp.text
        acc_body = acc_resp.json()
        alice_pat = acc_body["token"]
        assert acc_body["actor_id"] == "alice-lab"
        assert alice_pat.startswith("avgrs_pat_")

        # Reusing the same invite returns 409.
        reuse_resp = client.post(
            "/api/v1/invites/accept",
            json={"invite_code": invite_code, "username": "Alice Clone"},
        )
        assert reuse_resp.status_code == 409

        # Non-admin cannot mint invites.
        alice_h = _auth_header(alice_pat)
        denied_inv = client.post(
            "/api/v1/admin/invites",
            headers=alice_h,
            json={"label": "nope", "roles": ["CONTRIBUTOR"], "expires_in_sec": 300},
        )
        assert denied_inv.status_code == 403
        assert denied_inv.json()["error"]["code"] == ApiErrorCode.FORBIDDEN

        # 3. Authenticated user mints a second PAT for another agent (same actor_id).
        mint_resp = client.post(
            "/api/v1/me/tokens",
            headers=alice_h,
            json={"label": "alice-gpu"},
        )
        assert mint_resp.status_code == 201, mint_resp.text
        gpu_body = mint_resp.json()
        gpu_token_id = gpu_body["token_id"]
        gpu_pat = gpu_body["token"]
        assert gpu_pat.startswith("avgrs_pat_")

        me_gpu = client.get("/api/v1/me", headers=_auth_header(gpu_pat))
        assert me_gpu.status_code == 200
        assert me_gpu.json()["actor_id"] == "alice-lab"

        # 4. Listing tokens returns metadata ONLY (no raw token or token_hash).
        list_resp = client.get("/api/v1/me/tokens", headers=alice_h)
        assert list_resp.status_code == 200
        items = list_resp.json()["items"]
        assert len(items) == 2
        serialized = repr(items)
        assert alice_pat not in serialized
        assert gpu_pat not in serialized
        assert "token_hash" not in serialized

        # 5. Another user cannot revoke Alice's token.
        inv2 = client.post(
            "/api/v1/admin/invites",
            headers=admin_h,
            json={"label": "bob", "roles": ["CONTRIBUTOR"], "expires_in_sec": 3600},
        ).json()["invite_code"]
        bob_pat = client.post(
            "/api/v1/invites/accept",
            json={"invite_code": inv2, "username": "bob"},
        ).json()["token"]
        cross_del = client.delete(
            f"/api/v1/me/tokens/{gpu_token_id}", headers=_auth_header(bob_pat)
        )
        assert cross_del.status_code in {403, 404}

        # 6. Alice revokes her GPU token -> immediate 401.
        del_resp = client.delete(f"/api/v1/me/tokens/{gpu_token_id}", headers=alice_h)
        assert del_resp.status_code in {200, 204}
        after_del = client.get("/api/v1/me", headers=_auth_header(gpu_pat))
        assert after_del.status_code == 401
        assert after_del.json()["error"]["code"] == ApiErrorCode.UNAUTHORIZED

        # Confirm DB never persisted raw PATs.
        conn = sqlite3.connect(str(db_path))
        try:
            dump = repr(conn.execute("SELECT * FROM api_tokens").fetchall())
            assert alice_pat not in dump
            assert gpu_pat not in dump
        finally:
            conn.close()


class TestFreeRegistrationPrototypeEndpoint:
    def test_register_endpoint_disabled_by_default_returns_404(self, tmp_path: Path):
        client, _ = _make_auth_app(tmp_path, enable_free_registration=False)
        resp = client.post(
            "/api/v1/auth/register",
            json={"actor_id": "swarm-bot-1"},
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == ApiErrorCode.NOT_FOUND

    def test_register_endpoint_enabled_for_swarm_prototype(self, tmp_path: Path):
        client, db_path = _make_auth_app(tmp_path, enable_free_registration=True)

        resp = client.post(
            "/api/v1/auth/register",
            json={"actor_id": "swarm-bot-1"},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["actor_id"] == "swarm-bot-1"
        token = data["token"]
        assert token.startswith("avgrs_pat_")

        # Never grants admin privileges.
        me = client.get("/api/v1/me", headers=_auth_header(token)).json()
        assert me["actor_id"] == "swarm-bot-1"
        assert "SYSTEM_ADMIN" not in me["roles"]
        assert "DIRECTION_ADMIN" not in me["roles"]

        # Duplicate actor_id rejected.
        dup = client.post("/api/v1/auth/register", json={"actor_id": "swarm-bot-1"})
        assert dup.status_code == 409

        # Cannot spoof another user's sponsor_actor_id on open self-registration.
        spoof = client.post(
            "/api/v1/auth/register",
            json={"actor_id": "swarm-evil-clone", "sponsor_actor_id": "swarm-bot-1"},
        )
        assert spoof.status_code in {400, 403}

        # Seeds root identity in actor_reputation for snapshot cutoffs.
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT sponsor_actor_id FROM actor_reputation "
                "WHERE sponsor_actor_id=?",
                ("swarm-bot-1",),
            ).fetchone()
            assert row == ("swarm-bot-1",)
        finally:
            conn.close()


class TestSecretMintingIdempotencyAttenuationAndBootstrap:
    def test_secret_minting_endpoints_reject_idempotency_replay_and_never_store_secrets(
        self, tmp_path: Path
    ):
        client, db_path = _make_auth_app(tmp_path, enable_free_registration=True)
        admin_h = _auth_header("avgrs-bootstrap-admin-token")

        # 1. POST /api/v1/admin/invites
        inv_headers = {**admin_h, "Idempotency-Key": "inv-key-1"}
        inv_body = {
            "label": "secret-inv",
            "roles": ["CONTRIBUTOR", "AUDITOR"],
            "expires_in_sec": 3600,
        }
        r1 = client.post("/api/v1/admin/invites", headers=inv_headers, json=inv_body)
        assert r1.status_code == 201, r1.text
        invite_code = r1.json()["invite_code"]

        # 2. POST /api/v1/invites/accept
        acc_headers = {"Idempotency-Key": "acc-key-1"}
        acc_body = {"invite_code": invite_code, "username": "alice"}
        r2 = client.post("/api/v1/invites/accept", headers=acc_headers, json=acc_body)
        assert r2.status_code == 201, r2.text
        alice_pat = r2.json()["token"]

        # 3. POST /api/v1/auth/register
        reg_headers = {"Idempotency-Key": "reg-key-1"}
        reg_body = {"actor_id": "swarm-idemp-1"}
        r3 = client.post("/api/v1/auth/register", headers=reg_headers, json=reg_body)
        assert r3.status_code == 201, r3.text
        reg_pat = r3.json()["token"]

        # 4. POST /api/v1/me/tokens
        mint_headers = {**_auth_header(alice_pat), "Idempotency-Key": "mint-key-1"}
        mint_body = {"label": "alice-agent"}
        r4 = client.post("/api/v1/me/tokens", headers=mint_headers, json=mint_body)
        assert r4.status_code == 201, r4.text
        mint_pat = r4.json()["token"]

        # Non-secret tombstones must be persisted unconditionally in `idempotency`,
        # and plaintext secrets / invite_code must NEVER appear there.
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute("SELECT key, data FROM idempotency").fetchall()
            stored_keys = {row[0] for row in rows}
            assert {
                "inv-key-1",
                "acc-key-1",
                "reg-key-1",
                "mint-key-1",
            } <= stored_keys
            dump = repr(rows)
            for secret in (invite_code, alice_pat, reg_pat, mint_pat):
                assert secret not in dump
        finally:
            conn.close()

        # Recreate a fresh app against the same SQLite DB; all 4 retries return 409.
        restarted, _ = _make_auth_app(tmp_path, enable_free_registration=True)
        assert (
            restarted.post(
                "/api/v1/admin/invites", headers=inv_headers, json=inv_body
            ).status_code
            == 409
        )
        assert (
            restarted.post(
                "/api/v1/invites/accept", headers=acc_headers, json=acc_body
            ).status_code
            == 409
        )
        assert (
            restarted.post(
                "/api/v1/auth/register", headers=reg_headers, json=reg_body
            ).status_code
            == 409
        )
        assert (
            restarted.post(
                "/api/v1/me/tokens", headers=mint_headers, json=mint_body
            ).status_code
            == 409
        )

    def test_pat_scope_attenuation_and_no_silent_admin_inheritance(
        self, tmp_path: Path
    ):
        policy, clock, _ = _make_auth_policy(tmp_path)
        admin, _ = policy.bootstrap_admin(actor_id="owner", display_name="Owner")

        # Narrow PAT minted by an admin must NOT inherit admin privileges.
        _, narrow_admin_pat = policy.mint_token(
            actor=admin,
            label="readonly-admin-pat",
            scopes=frozenset(
                {AuthAction.READ_DIRECTION, AuthAction.READ_OBSERVABILITY}
            ),
        )
        narrow_admin = policy.authenticate(f"Bearer {narrow_admin_pat}")
        with pytest.raises(ServiceError) as exc_info:
            policy.authorize(narrow_admin, AuthAction.ADMIN_DIRECTION, now=clock.now())
        assert exc_info.value.code is ApiErrorCode.FORBIDDEN

        # Cannot mint a broader or unscoped PAT from a narrow PAT.
        with pytest.raises(ServiceError) as exc_info:
            policy.mint_token(
                actor=narrow_admin,
                label="escalate-unscoped",
                scopes=None,
            )
        assert exc_info.value.code is ApiErrorCode.FORBIDDEN

        with pytest.raises(ServiceError) as exc_info:
            policy.mint_token(
                actor=narrow_admin,
                label="escalate-broader",
                scopes=frozenset({AuthAction.SUBMIT_PROPOSAL}),
            )
        assert exc_info.value.code is ApiErrorCode.FORBIDDEN

        # Sibling token revocation from a narrow PAT without explicit scope is denied.
        sibling_meta, _ = policy.mint_token(
            actor=admin,
            label="sibling",
            scopes=frozenset({AuthAction.READ_DIRECTION}),
        )
        with pytest.raises(ServiceError) as exc_info:
            policy.revoke_token(actor=narrow_admin, token_id=sibling_meta.token_id)
        assert exc_info.value.code is ApiErrorCode.FORBIDDEN

    def test_bootstrapped_owner_starts_at_dispute_and_repin_tier(self, tmp_path: Path):
        from avgrs.service import ReputationConfig

        rep_cfg = ReputationConfig()
        client, db_path = _make_auth_app(tmp_path, enable_free_registration=False)
        admin_h = _auth_header("avgrs-bootstrap-admin-token")
        owner_id = client.get("/api/v1/me", headers=admin_h).json()["actor_id"]

        inv_code = client.post(
            "/api/v1/admin/invites",
            headers=admin_h,
            json={
                "label": "ordinary-alice",
                "roles": ["CONTRIBUTOR", "AUDITOR", "EVIDENCER", "REVIEWER"],
                "expires_in_sec": 3600,
            },
        ).json()["invite_code"]
        alice_id = client.post(
            "/api/v1/invites/accept",
            json={"invite_code": inv_code, "username": "alice"},
        ).json()["actor_id"]

        conn = sqlite3.connect(str(db_path))
        try:
            owner_row = conn.execute(
                "SELECT rep FROM actor_reputation WHERE sponsor_actor_id=?",
                (owner_id,),
            ).fetchone()
            alice_row = conn.execute(
                "SELECT rep FROM actor_reputation WHERE sponsor_actor_id=?",
                (alice_id,),
            ).fetchone()
            assert owner_row is not None
            assert owner_row[0] >= max(rep_cfg.dispute_min_rep, rep_cfg.repin_min_rep)
            assert alice_row is not None
            assert alice_row[0] == rep_cfg.initial_rep
        finally:
            conn.close()
