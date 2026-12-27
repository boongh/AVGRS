"""Provider-independent contracts for the local beta."""

import json
import tomllib
from pathlib import Path
from secrets import token_bytes, token_urlsafe

import pytest
import yaml

from avgrs.client import AvgrsClient
from avgrs.protocol.schemas import (
    ENDPOINT_SPECS,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    build_openapi_spec,
    load_openapi_spec,
)


def test_beta_release():
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    web = json.loads((root / "web/package.json").read_text())
    assert PROTOCOL_VERSION == SCHEMA_VERSION == "0.2.5"
    assert web["version"] == project["version"] == PROTOCOL_VERSION
    assert build_openapi_spec() == load_openapi_spec()


def test_base_stack_is_standalone():
    compose = Path(__file__).resolve().parents[2] / "deploy/beta/compose.yaml"
    assert compose.is_file(), "missing standalone beta stack"
    services = yaml.safe_load(compose.read_text())["services"]
    assert "api" in services
    assert not services["api"].get("ports")
    assert "cloudflared" not in services
    assert "cloudflared" not in compose.read_text().lower()


def test_beta_reopens_without_ingress(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from avgrs.server.app import ServerConfig, create_app

    for key in ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "TUNNEL_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    owner = token_urlsafe(32)
    config = ServerConfig(
        beta=True,
        use_sqlite_auth=True,
        bootstrap_admin_token=owner,
        assignment_secret=token_bytes(32),
        db_path=str(tmp_path / "beta.sqlite3"),
        blob_root=str(tmp_path / "blobs"),
    )
    with TestClient(create_app(config=config)) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/api/v1/directions").status_code == 401
        privileged = client.post(
            "/api/v1/admin/invites",
            headers={"Authorization": f"Bearer {owner}"},
            json={"label": "admin", "roles": ["SYSTEM_ADMIN"], "expires_in_sec": 900},
        )
        assert privileged.status_code == 403
        invite = client.post(
            "/api/v1/admin/invites",
            headers={"Authorization": f"Bearer {owner}"},
            json={"label": "trial", "roles": ["CONTRIBUTOR"], "expires_in_sec": 900},
        )
        assert invite.status_code == 201
        join = client.post(
            "/api/v1/invites/accept",
            json={"invite_code": invite.json()["invite_code"], "username": "Taylor"},
        )
        assert join.status_code == 201
        headers = {"Authorization": "Bearer " + join.json()["token"]}
    with TestClient(create_app(config=config)) as client:
        assert client.get("/api/v1/me", headers=headers).json()["actor_id"] == "taylor"
        assert client.get("/api/v1/admin/users", headers=headers).status_code == 403


@pytest.mark.parametrize(
    "method, path",
    [
        ("DELETE", "/api/v1/admin/invites/{invite_id}"),
        ("GET", "/api/v1/admin/users/{actor_id}/tokens"),
        ("DELETE", "/api/v1/admin/users/{actor_id}/tokens/{token_id}"),
        ("GET", "/api/v1/admin/overview"),
    ],
)
def test_governance_contract(method, path):
    assert (method, path) in {(spec.method, spec.path) for spec in ENDPOINT_SPECS}


def test_transport_credentials_cannot_replace_avgrs_authorization():
    with pytest.raises(ValueError):
        AvgrsClient(
            "https://agent.example",
            bearer_token="test",
            extra_headers={"aUtHoRiZaTiOn": "invalid"},
        )
