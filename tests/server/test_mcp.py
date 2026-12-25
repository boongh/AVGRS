"""Python-only parity checks for the two transports over a shared service."""

from importlib import import_module

import pytest

pytest.importorskip("jsonschema")
pytest.importorskip("mcp.server")
TestClient = pytest.importorskip("fastapi.testclient").TestClient
server = import_module("avgrs.server")


def _call(client, tool, **arguments):
    response = client.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    assert response.status_code == 200
    return response.json()["result"]


def test_mcp_and_rest_share_service_and_idempotency(tmp_path):
    config = server.ServerConfig(
        db_path=str(tmp_path / "db"),
        blob_root=str(tmp_path / "blobs"),
        enable_test_clock=True,
        enable_mcp=True,
    )
    with TestClient(
        server.create_app(config=config), base_url="http://localhost:8000"
    ) as client:
        health = _call(client, "getHealth")
        assert health["structuredContent"] == client.get("/api/v1/health").json()
        first = _call(
            client, "advanceTestClock", body={"seconds": 5}, idempotency_key="same"
        )
        assert not first["isError"]
        replay = client.post(
            "/api/v1/_test/clock/advance",
            json={"seconds": 5},
            headers={"Idempotency-Key": "same"},
        )
        assert first["structuredContent"] == replay.json()
        assert _call(client, "getTestClock")["structuredContent"] == {
            "now": replay.json()["now"]
        }


def test_mcp_and_rest_share_actor_and_error_handling(tmp_path, monkeypatch):
    monkeypatch.setenv("AVGRS_PROPOSER_TOKEN", "sample-proposer")
    monkeypatch.setenv("AVGRS_AUDITOR_TOKEN", "sample-worker")
    config = server.ServerConfig(
        db_path=str(tmp_path / "db"),
        blob_root=str(tmp_path / "blobs"),
        enable_mcp=True,
    )
    with TestClient(
        server.create_app(config=config), base_url="http://localhost:8000"
    ) as client:
        body = {"worker_id": "worker", "work_kind": "DISPUTE_REVIEW"}
        for token, status in (
            (None, 401),
            ("sample-proposer", 403),
            ("sample-worker", 403),
        ):
            if token:
                client.headers["Authorization"] = f"Bearer {token}"
            http = client.post("/api/v1/leases/claim", json=body)
            result = _call(client, "claimLease", body=body)
            assert http.status_code == status
            assert result["isError"]
            assert result["structuredContent"] == http.json()
        assert set(_call(client, "getMe")["structuredContent"]["roles"]) == {
            "CONTRIBUTOR",
            "AUDITOR",
            "EVIDENCER",
            "REVIEWER",
        }
        response = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        names = {tool["name"] for tool in response.json()["result"]["tools"]}
        assert "getHealth" in names
        assert {"advanceTestClock", "getTestClock"}.isdisjoint(names)


def test_mcp_excludes_all_admin_endpoints(tmp_path):
    from avgrs.protocol.schemas import ENDPOINT_SPECS

    config = server.ServerConfig(
        db_path=str(tmp_path / "db"),
        blob_root=str(tmp_path / "blobs"),
        enable_test_clock=True,
        enable_mcp=True,
        use_sqlite_auth=True,
        bootstrap_admin_token="admin-tok",
    )
    with TestClient(
        server.create_app(config=config), base_url="http://localhost:8000"
    ) as client:
        response = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer admin-tok",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        )
        assert response.status_code == 200
        names = {tool["name"] for tool in response.json()["result"]["tools"]}
        admin_ops = {
            spec.operation_id
            for spec in ENDPOINT_SPECS
            if spec.path.startswith("/api/v1/admin/") or spec.tag == "Admin"
        }
        assert admin_ops, "Expected admin operations in ENDPOINT_SPECS"
        assert admin_ops.isdisjoint(names), (
            f"Admin operations leaked to MCP: {admin_ops & names}"
        )
        assert "listAllRepins" in names
