"""Private beta governance HTTP contracts and SQLite credential boundaries."""

from collections.abc import Iterator
from pathlib import Path
from secrets import token_urlsafe

import pytest

from avgrs.protocol.schemas import COMPONENT_SCHEMAS, PROTOCOL_VERSION
from avgrs.service.adapters import SqliteStateStore
from avgrs.service.adapters import TestClock as ManualClock
from avgrs.service.auth import Actor, SqliteTokenAuthPolicy
from avgrs.service.handlers import ServiceError

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from avgrs.server.app import ServerConfig, create_app

ADMIN = "/api/v1/admin"
ME = "/api/v1/me"
MONTH = 30 * 86400


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    secret = token_urlsafe(32)
    app = create_app(
        config=ServerConfig(
            db_path=str(tmp_path / "local.db"),
            blob_root=str(tmp_path / "blobs"),
            use_sqlite_auth=True,
            enable_test_clock=True,
            bootstrap_admin_token=secret,
        )
    )
    with TestClient(
        app, headers={**bearer(secret), "AVGRS-Governance": "extended"}
    ) as http:
        yield http


def invite(client: TestClient, role: str = "CONTRIBUTOR") -> dict[str, str]:
    response = client.post(
        f"{ADMIN}/invites",
        json={
            "label": "private-note",
            "roles": [role],
            "expires_in_sec": 900,
        },
    )
    assert response.status_code == 201
    return response.json()


def join(client: TestClient, code: str, name: str = "Lee") -> str:
    response = client.post(
        "/api/v1/invites/accept", json={"username": name, "invite_code": code}
    )
    assert response.status_code == 201
    return response.json()["token"]


def test_pending_invite_revocation(client: TestClient) -> None:
    issued = invite(client)
    code = issued["invite_code"]
    response = client.get(f"{ADMIN}/invites")
    assert code.partition(".")[0] not in response.text
    [row] = response.json()["invites"]
    assert row["invite_id"] == issued["invite_id"]
    assert row["created_at"] == row["expires_at"] - 900
    assert row["status"] == "active" and row["revoked_at"] is None
    assert client.get(f"{ADMIN}/overview").json()["pending_invites"] == 1
    path = f"{ADMIN}/invites/{row['invite_id']}"
    deleted = client.delete(path)
    assert deleted.status_code == 204 and not deleted.content
    assert (
        client.post(
            "/api/v1/invites/accept",
            json={
                "invite_code": code,
                "username": "Lee",
            },
        ).status_code
        == 404
    )
    [row] = client.get(f"{ADMIN}/invites").json()["invites"]
    assert row["status"] == "revoked" and row["revoked_at"] is not None
    assert client.get(f"{ADMIN}/overview").json()["pending_invites"] == 0
    used = invite(client)
    join(client, used["invite_code"])
    assert client.delete(f"{ADMIN}/invites/{used['invite_id']}").status_code == 409
    expired = invite(client)
    client.post("/api/v1/_test/clock/advance", json={"seconds": 901})
    assert client.delete(f"{ADMIN}/invites/{expired['invite_id']}").status_code == 409


def test_admin_only(client: TestClient) -> None:
    user = join(client, invite(client)["invite_code"])
    scoped = client.post(
        f"{ME}/tokens",
        json={
            "label": "scoped",
            "scopes": ["CREATE_INVITE", "MANAGE_TOKENS"],
        },
    ).json()["token"]
    for method, path in [
        ("GET", "/overview"),
        ("GET", "/users/lee/tokens"),
        ("DELETE", "/users/lee/tokens/unknown"),
        ("DELETE", "/invites/unknown"),
    ]:
        for headers, status in [
            (bearer(""), 401),
            (bearer(user), 403),
            (bearer(scoped), 403),
        ]:
            res = client.request(method, ADMIN + path, headers=headers)
            assert res.status_code == status, (method, path, res.text)


def test_selective_revocation_and_overview(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def usage(self: SqliteStateStore, actor_id: str | None = None) -> int:
        return {None: 45, "lee": 12}.get(actor_id, 0)

    monkeypatch.setattr(SqliteStateStore, "beta_storage_usage", usage, raising=False)
    issued = invite(client)
    user = join(client, issued["invite_code"])
    agent = client.post(
        f"{ME}/tokens", headers=bearer(user), json={"label": "private-agent"}
    ).json()
    path = f"{ADMIN}/users/lee/tokens"
    response = client.get(path)
    assert response.status_code == 200
    assert agent["token"] not in response.text and user not in response.text
    assert response.json() == client.get(f"{ME}/tokens", headers=bearer(user)).json()
    tid = agent["token_id"]
    assert client.delete(f"{ADMIN}/users/owner/tokens/{tid}").status_code == 404
    deletion = client.delete(f"{path}/{tid}")
    assert deletion.status_code == 204 and not deletion.content
    assert client.get(ME, headers=bearer(agent["token"])).status_code == 401
    assert client.get(ME, headers=bearer(user)).status_code == 200
    [lee] = client.get(f"{ADMIN}/users?invited_by=owner").json()["users"]
    assert lee["last_active_at"] and lee["active_token_count"] == 1
    assert lee["storage_bytes"] == 12
    assert client.post(f"{ADMIN}/users/lee/disable").status_code == 200
    assert client.get(ME, headers=bearer(user)).status_code == 401
    [lee] = client.get(f"{ADMIN}/users?invited_by=owner").json()["users"]
    assert lee["active_token_count"] == 0
    assert all(t["revoked_at"] for t in client.get(path).json()["items"])
    response = client.get(f"{ADMIN}/overview")
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    Draft202012Validator(
        {
            "components": {"schemas": dict(COMPONENT_SCHEMAS)},
            "$ref": "#/components/schemas/AdminOverviewResponse",
        }
    ).validate(data)
    assert data["active_users"] == data["disabled_users"] == 1
    assert data["total_users"] == 2 and data["active_leases"] == 0
    assert data["server_version"] == PROTOCOL_VERSION and data["storage_bytes"] == 45
    actions = data["recent_actions"]
    assert actions[0]["actor_id"] == "owner" and actions[0]["target"] == "lee"
    assert actions[0]["result"] == "success"
    assert any(tid in a["target"] for a in actions)
    for secret in [issued["invite_code"], agent["token"], user, "private-"]:
        assert secret not in response.text


def test_owner_recovery_and_failure_audit(client: TestClient) -> None:
    admin = join(client, invite(client, "SYSTEM_ADMIN")["invite_code"], "Pat")
    assert client.delete(f"{ME}/tokens/bootstrap").status_code == 409
    assert (
        client.delete(
            f"{ADMIN}/users/owner/tokens/bootstrap", headers=bearer(admin)
        ).status_code
        == 409
    )
    assert (
        client.post(f"{ADMIN}/users/owner/disable", headers=bearer(admin)).status_code
        == 409
    )
    assert client.get(ME).status_code == 200
    secret = token_urlsafe(20)
    assert client.delete(f"{ADMIN}/invites/{secret}").status_code == 404
    response = client.get(f"{ADMIN}/overview")
    assert secret not in response.text
    assert any(
        a["actor_id"] == "pat" and a["result"] != "success"
        for a in response.json()["recent_actions"]
    )


def beta_policy(tmp_path: Path) -> tuple[SqliteTokenAuthPolicy, ManualClock, Actor]:
    clock = ManualClock()
    policy = SqliteTokenAuthPolicy(
        db_path=str(tmp_path / "beta.db"), clock=clock, beta=True
    )
    _, token = policy.bootstrap_admin(token=token_urlsafe(32))
    return policy, clock, policy.authenticate("Bearer " + token)


def test_beta_rejects_legacy_privileged_invites(tmp_path: Path) -> None:
    policy, clock, owner = beta_policy(tmp_path)
    legacy = SqliteTokenAuthPolicy(state_store=policy.store, clock=clock)
    for role, existing in [
        ("SYSTEM_ADMIN", None),
        ("DIRECTION_ADMIN", None),
        ("CONTRIBUTOR", "owner"),
    ]:
        roles = frozenset({role})
        with pytest.raises(ServiceError):
            policy.create_invite(
                created_by=owner,
                label="trial",
                roles=roles,
                existing_actor_id=existing,
                expires_at=clock.now() + 60,
            )
        code = legacy.create_invite(
            created_by=owner,
            label="trial",
            roles=roles,
            existing_actor_id=existing,
            expires_at=clock.now() + 60,
        )
        with pytest.raises(ServiceError):
            policy.accept_invite(invite_code=code, username="Lee")


def test_beta_pat_limits(tmp_path: Path) -> None:
    policy, clock, owner = beta_policy(tmp_path)
    code = policy.create_invite(
        created_by=owner,
        label="trial",
        roles=frozenset({"CONTRIBUTOR"}),
        expires_at=clock.now() + 60,
    )
    _, raw = policy.accept_invite(invite_code=code, username="Lee")
    actor = policy.authenticate("Bearer " + raw)
    deadline = clock.now() + MONTH
    assert policy.list_tokens(actor=actor)[0].expires_at == deadline
    read = frozenset({"READ_DIRECTION"})
    for scopes, expiry in [
        (None, deadline),
        (frozenset(), deadline),
        (read, None),
        (read, deadline + 1),
        (frozenset({"CREATE_INVITE"}), deadline),
        (frozenset({"MANAGE_TOKENS"}), deadline),
        (frozenset({"ADMIN_DIRECTION"}), deadline),
    ]:
        with pytest.raises(ServiceError):
            policy.mint_token(
                actor=actor, label="agent", scopes=scopes, expires_at=expiry
            )
    clock.advance(100)
    meta, token = policy.mint_token(
        actor=actor, label="agent", scopes=read, expires_at=clock.now() + MONTH
    )
    assert meta.expires_at == deadline
    child = policy.authenticate("Bearer " + token)
    with pytest.raises(ServiceError):
        policy.mint_token(actor=child, label="nested", scopes=read, expires_at=deadline)
    _, browser = policy.mint_token(actor=owner, label="browser", expires_at=deadline)
    assert policy.authenticate("Bearer " + browser).has_role("SYSTEM_ADMIN")
    clock.advance(MONTH - 100)
    for expired in [raw, token, browser]:
        with pytest.raises(ServiceError):
            policy.authenticate("Bearer " + expired)


def test_rejected_invite_is_audited_without_request_data(client: TestClient) -> None:
    secret = token_urlsafe(32)
    result = client.post(
        f"{ADMIN}/invites",
        json={
            "label": secret,
            "roles": ["CONTRIBUTOR"],
            "expires_in_sec": 60,
            "existing_actor_id": secret,
        },
    )
    assert result.status_code == 404
    overview = client.get(f"{ADMIN}/overview")
    assert secret not in overview.text
    [entry] = overview.json()["recent_actions"]
    assert entry["actor_id"] == "owner"
    assert entry["operation"] == "create_invite"
    assert entry["result"] == "NOT_FOUND"


def test_last_admin_guard_ignores_scoped_credentials(tmp_path: Path) -> None:
    policy = SqliteTokenAuthPolicy(
        db_path=str(tmp_path / "owner.db"), clock=ManualClock()
    )
    _, raw = policy.bootstrap_admin()
    owner = policy.authenticate("Bearer " + raw)
    assert owner.token_id is not None
    policy.mint_token(
        actor=owner, label="read only", scopes=frozenset({"READ_DIRECTION"})
    )
    with pytest.raises(ServiceError) as error:
        policy.revoke_token(actor=owner, token_id=owner.token_id)
    assert error.value.status_code == 409
    assert policy.authenticate("Bearer " + raw) == owner


def test_invite_and_audit_persist_across_restart(tmp_path: Path) -> None:
    db_path = str(tmp_path / "restart.db")
    clock = ManualClock()
    policy = SqliteTokenAuthPolicy(db_path=db_path, clock=clock, beta=True)
    owner, raw = policy.bootstrap_admin(token=token_urlsafe(32))
    identifier, code = policy.issue_invite(
        created_by=owner,
        label="trial",
        roles=frozenset({"AUDITOR"}),
        expires_at=clock.now() + 60,
    )
    policy.revoke_invite(actor=owner, invite_id=identifier)
    policy.store._db.close()
    reopened = SqliteTokenAuthPolicy(db_path=db_path, clock=clock, beta=True)
    owner = reopened.authenticate("Bearer " + raw)
    with pytest.raises(ServiceError):
        reopened.accept_invite(invite_code=code, username="Lee")
    data = reopened.overview_admin(actor=owner, version=PROTOCOL_VERSION)
    assert data["pending_invites"] == 0
    assert identifier in str(data["recent_actions"])
    assert code not in str(data)


def test_local_participant_renewal(tmp_path):
    policy, clock, owner = beta_policy(tmp_path)
    code = policy.create_invite(
        created_by=owner,
        label="trial",
        roles=frozenset({"CONTRIBUTOR"}),
        expires_at=clock.now() + 60,
    )
    actor, raw = policy.accept_invite(invite_code=code, username="Lee")
    with pytest.raises(ServiceError):
        policy.recover_participant(actor=actor, actor_id="lee")
    with pytest.raises(ServiceError):
        policy.recover_participant(actor=owner, actor_id="owner")
    clock.advance(MONTH)
    with pytest.raises(ServiceError):
        policy.authenticate("Bearer " + raw)
    token = policy.recover_participant(actor=owner, actor_id="lee")
    renewed = policy.authenticate("Bearer " + token)
    assert renewed.actor_id == actor.actor_id and renewed.roles == actor.roles
    assert policy.list_tokens(actor=renewed)[-1].expires_at == clock.now() + MONTH
    action = policy.overview_admin(actor=owner, version="test")["recent_actions"][0]
    assert action["operation"] == "recover_participant" and action["target"] == "lee"
    policy.disable_user(actor=owner, target_actor_id="lee")
    with pytest.raises(ServiceError):
        policy.recover_participant(actor=owner, actor_id="lee")


def test_pending_reputation_only_in_extended_admin_view(client):
    [owner] = client.get(f"{ADMIN}/reputation").json()["sponsors"]
    assert owner["pending_rep"] == 0 and owner["next_settlement_at"] is None
    fields = {"pending_rep", "next_settlement_at"}
    assert fields.isdisjoint(client.get(f"{ME}/reputation").json())
    client.headers.pop("AVGRS-Governance")
    [legacy] = client.get(f"{ADMIN}/reputation").json()["sponsors"]
    assert fields.isdisjoint(legacy)


def test_nonbeta_legacy_admin_shape(client):
    client.headers.pop("AVGRS-Governance", None)
    assert set(invite(client)) == {"invite_code"}
    [row] = client.get(f"{ADMIN}/invites").json()["invites"]
    assert {"invite_id", "created_at", "revoked_at"}.isdisjoint(row)
    [owner] = client.get(f"{ADMIN}/users").json()["users"]
    assert {"last_active_at", "storage_bytes"}.isdisjoint(owner)
